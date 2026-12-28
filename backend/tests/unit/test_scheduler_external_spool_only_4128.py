"""An "External spool only" job is matched against the external spools alone (#4128).

Every matcher in the scheduler has to agree on that: choosing any printer of a
model, mapping a job on its own printer, checking a stored mapping again, and
the last look before the job is sent. None of them may fall back to the AMS,
because a slot sent without a tray is one the printer fills from there.
"""

import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.core.filament_scope import FilamentRule, FilamentScope, GroupFilamentPolicy, spool_hold_message
from backend.app.models.print_queue import PrintQueueItem
from backend.app.services.external_spool import matchable_trays
from backend.app.services.print_scheduler import FilamentScopeHold, PrintScheduler, _ModelCandidate
from backend.tests.unit.test_scheduler_model_filament_short_3137 import (
    _add_item,
    _get_item,
    queue_db,  # noqa: F401 - fixture
)

WHERE = "on the external spool"
NO_PLA = FilamentScope((GroupFilamentPolicy("Friends", "block", (FilamentRule("material", "PLA"),)),))
AMS_PETG = [{"id": "0", "tray": [{"id": "0", "tray_type": "PETG", "tray_color": "FF0000FF", "tray_info_idx": ""}]}]
EMPTY_AMS = [{"id": "0", "tray": [{"id": "0"}]}]
PETG_RED = {"slot_id": 1, "type": "PETG", "color": "#FF0000", "tray_info_idx": "", "used_grams": 10.0}


def _vt(filament: str | None, tray_id: int = 254, color: str = "FF0000FF") -> dict:
    return {"id": str(tray_id), "tray_type": filament or "", "tray_color": color if filament else "", "remain": -1}


def _status(ams, vt, *, dual: bool = False, fts: bool = False):
    second = "0.4" if dual else ""
    return SimpleNamespace(
        raw_data={"ams": ams, "vt_tray": vt, "ams_extruder_map": {"0": 0} if dual else {}},
        nozzles=[SimpleNamespace(nozzle_diameter="0.4"), SimpleNamespace(nozzle_diameter=second)],
        fila_switch=SimpleNamespace(installed=fts),
        ams_filament_backup=None,
        connected=True,
        state="IDLE",
    )


def _pin(statuses: dict):
    return patch(
        "backend.app.services.print_scheduler.printer_manager.get_status",
        MagicMock(side_effect=statuses.get),
    )


class _Case:
    """A pinned job on printer 1 whose file asks for ``required``."""

    def __init__(self, status, required=(PETG_RED,), **item):
        self.scheduler = PrintScheduler()
        self.db = MagicMock(commit=AsyncMock())
        self.scheduler._get_bool_setting = AsyncMock(return_value=False)
        self.scheduler._get_printer = AsyncMock(return_value=SimpleNamespace(model="P1S", name="P1S-1"))
        values = {"id": 7, "library_file_id": 3, "plate_id": 1, "printer_id": 1, "status": "pending"}
        values |= {"skip_filament_check": False, "external_spool_only": True, "use_ams": True}
        self.item = PrintQueueItem(**{**values, **item})
        self.required = [dict(r) for r in required]
        self.scheduler._source_file_path = AsyncMock(return_value=MagicMock(exists=MagicMock(return_value=True)))
        self.status = status

    async def _call(self, name, *args, **kwargs):
        parser = "backend.app.services.filament_requirements.extract_filament_requirements"
        with _pin({1: self.status}), patch(parser, MagicMock(return_value=self.required)):
            return await getattr(self.scheduler, name)(self.db, *args, **kwargs)

    async def ensure(self):
        """What dispatch settles: (mapping, hold or failure, what the job waits for)."""
        answer = await self._call("_ensure_ams_mapping", 1, self.item)
        missing = await self._call("_unmatched_filament", self.item)
        stored = json.loads(self.item.ams_mapping) if self.item.ams_mapping else None
        return stored, answer, [r["type"] for r in missing]


class TestPinnedJob:
    async def test_takes_the_external_spool_though_the_ams_has_the_filament(self):
        assert await _Case(_status(AMS_PETG, [_vt("PETG")])).ensure() == ([254], None, [])

    async def test_without_the_flag_the_ams_is_used_as_before(self):
        case = _Case(_status(AMS_PETG, [_vt(None)]), external_spool_only=False)
        assert await case.ensure() == ([0], None, [])

    @pytest.mark.parametrize("on_holder", [None, "PLA"])
    async def test_waits_when_only_the_ams_has_it(self, on_holder):
        """No fallback: the job is left unmapped and names what it waits for."""
        case = _Case(_status(AMS_PETG, [_vt(on_holder)]))
        assert await case.ensure() == (None, None, ["PETG"])
        assert await case._call("_unmatched_on", case.item, 1) == [f"PETG #FF0000 {WHERE}"]

    async def test_waits_when_the_ams_and_the_holder_are_empty(self):
        """The printer reported both, so sending it unmapped is not an answer."""
        assert await _Case(_status(EMPTY_AMS, [_vt(None)])).ensure() == (None, None, ["PETG"])

    async def test_waits_instead_of_failing_on_a_printer_without_an_ams(self):
        assert await _Case(_status([], [_vt("PLA")])).ensure() == (None, None, ["PETG"])

    async def test_a_holder_without_a_filament_set_is_taken_when_there_is_no_ams(self):
        assert await _Case(_status([], [_vt(None)])).ensure() == ([254], None, [])

    async def test_is_held_until_the_printer_reports(self):
        mapping, answer, _ = await _Case(SimpleNamespace(raw_data={}, nozzles=[], fila_switch=None)).ensure()
        assert mapping is None
        assert isinstance(answer, FilamentScopeHold)
        assert "external spool" in answer.reason

    async def test_a_file_naming_no_filament_is_not_left_to_the_printer(self):
        case = _Case(_status(AMS_PETG, [_vt("PETG")]), required=())
        _, answer, _ = await case.ensure()
        assert isinstance(answer, FilamentScopeHold)

    async def test_a_rack_printer_has_nothing_to_offer_yet(self):
        rack = [_vt("PETG", tray_id) for tray_id in (247, 248)]
        case = _Case(_status(AMS_PETG, rack))
        assert case.scheduler._build_loaded_filaments(case.status, external_only=True) == []
        assert (await case.ensure())[0] is None


class TestMatchableTrays:
    """What the "any printer of a model" checks count."""

    def test_without_the_ams(self):
        raw = {"ams": AMS_PETG, "vt_tray": [_vt("PLA")], "other": 1}
        assert matchable_trays(raw, True) == {"ams": [], "vt_tray": [_vt("PLA")], "other": 1}
        assert matchable_trays(raw, False) is raw

    def test_nothing_on_a_rack_printer(self):
        rack = _status([], [_vt("PETG", tray_id) for tray_id in (247, 248)])
        assert matchable_trays(rack.raw_data, True)["vt_tray"] == []
        with _pin({1: rack}):
            assert PrintScheduler()._get_missing_filament_types(1, ["PETG"], external_only=True) == ["PETG"]


# What the print dialog maps each of these to (externalSpool.test.ts), so the two can't disagree.
SHARED_CASES = json.loads(
    (
        Path(__file__).resolve().parents[3] / "frontend" / "src" / "__tests__" / "utils" / "externalSpoolCases.json"
    ).read_text(encoding="utf-8")
)


@pytest.mark.parametrize("case", SHARED_CASES, ids=lambda case: case["name"])
async def test_maps_what_the_print_dialog_maps(case):
    raw = case["status"]
    status = SimpleNamespace(
        raw_data={key: raw[key] for key in ("ams", "vt_tray", "ams_extruder_map")},
        nozzles=[SimpleNamespace(**nozzle) for nozzle in raw["nozzles"]],
        fila_switch=SimpleNamespace(**raw["fila_switch"]),
        ams_filament_backup=None,
    )
    job = _Case(status, required=case["required"])
    mapping = await job._call("_compute_ams_mapping_for_printer", 1, job.item)
    assert (mapping if any(tray >= 0 for tray in mapping or []) else None) == case["mapping"]


class TestForcedColour:
    FORCED = json.dumps([{"slot_id": 1, "type": "PETG", "color": "#FF0000", "force_color_match": True}])

    async def test_another_colour_on_the_holder_does_not_count(self):
        case = _Case(_status(AMS_PETG, [_vt("PETG", color="0000FFFF")]), filament_overrides=self.FORCED)
        assert await case.ensure() == (None, None, ["PETG"])

    async def test_the_colour_on_the_holder_does(self):
        case = _Case(_status(AMS_PETG, [_vt("PETG")]), filament_overrides=self.FORCED)
        assert await case.ensure() == ([254], None, [])


class TestTwoNozzles:
    """Ext-L (254) feeds the left nozzle (1), Ext-R (255) the right (0)."""

    BOTH = [_vt("PETG", 254), _vt("PETG", 255)]

    @pytest.mark.parametrize(("nozzle", "tray"), [(1, 254), (0, 255)])
    async def test_each_external_spool_feeds_its_own_nozzle(self, nozzle, tray):
        case = _Case(_status(AMS_PETG, self.BOTH, dual=True), required=({**PETG_RED, "nozzle_id": nozzle},))
        assert (await case.ensure())[0] == [tray]

    @pytest.mark.parametrize("fts", [False, True])
    async def test_the_spool_of_the_other_nozzle_does_not_count(self, fts):
        """Not with a Filament Track Switch either: it routes AMS slots."""
        status = _status(AMS_PETG, [_vt("PETG", 254), _vt(None, 255)], dual=True, fts=fts)
        case = _Case(status, required=({**PETG_RED, "nozzle_id": 0},))
        assert await case.ensure() == (None, None, ["PETG"])

    async def test_a_filament_on_each_nozzle(self):
        required = ({**PETG_RED, "nozzle_id": 0}, {**PETG_RED, "slot_id": 2, "nozzle_id": 1})
        assert (await _Case(_status(AMS_PETG, self.BOTH, dual=True), required=required).ensure())[0] == [255, 254]


class TestStoredMapping:
    async def test_one_onto_the_ams_is_matched_again(self):
        case = _Case(_status(AMS_PETG, [_vt("PETG")]), ams_mapping="[0]")
        assert await case.ensure() == ([254], None, [])

    async def test_one_onto_the_ams_is_not_kept_by_print_anyway(self):
        case = _Case(_status(AMS_PETG, [_vt("PETG")]), ams_mapping="[0]", skip_filament_check=True)
        assert (await case.ensure())[:2] == ([254], None)

    async def test_an_emptied_holder_does_not_send_it_to_the_ams(self):
        case = _Case(_status(AMS_PETG, [_vt(None)]), ams_mapping="[254]")
        assert await case.ensure() == (None, None, ["PETG"])

    async def test_one_that_fits_is_kept(self):
        assert (await _Case(_status(AMS_PETG, [_vt("PETG")]), ams_mapping="[254]").ensure())[0] == [254]

    async def test_start_asks_about_the_external_spool(self):
        case = _Case(_status(AMS_PETG, [_vt("PLA")]), ams_mapping="[0]")
        assert await case._call("missing_filament_for_start", case.item) == [f"PETG #FF0000 {WHERE}"]

    async def test_start_offers_print_anyway_with_nothing_loaded_anywhere(self):
        case = _Case(_status(EMPTY_AMS, [_vt(None)]))
        with _pin({1: case.status}):
            assert case.scheduler.start_mapping_unjudged(case.item) is False
        assert await case._call("missing_filament_for_start", case.item) == [f"PETG #FF0000 {WHERE}"]


class TestPrintAnyway:
    """It accepts another filament on the external spool, not the AMS."""

    @pytest.mark.parametrize("on_holder", [None, "PLA"])
    async def test_prints_from_whatever_is_on_the_holder(self, on_holder):
        case = _Case(_status(AMS_PETG, [_vt(on_holder)]), skip_filament_check=True)
        assert (await case.ensure())[:2] == ([254], None)

    async def test_stays_on_the_right_nozzle(self):
        status = _status(AMS_PETG, [_vt("PLA", 254), _vt("PLA", 255)], dual=True)
        case = _Case(status, required=({**PETG_RED, "nozzle_id": 0},), skip_filament_check=True)
        assert (await case.ensure())[:2] == ([255], None)

    @pytest.mark.parametrize("claimed", [False, True])
    async def test_a_spool_the_creator_may_not_use_is_named(self, claimed):
        case = _Case(_status(AMS_PETG, [_vt("PLA")]), skip_filament_check=True)
        case.scheduler._creator_filament_scope = AsyncMock(return_value=NO_PLA)
        _, answer, _ = await case.ensure()
        reason = answer.reason
        if claimed:
            reason = await case._call("_external_spool_violation", 1, case.item, claimed=True)
        assert "can't print with: PLA" in reason
        assert "waiting for the printer to report" not in reason

    @pytest.mark.parametrize(("nozzle", "named"), [(0, False), (1, True)])
    async def test_only_the_spool_of_the_nozzle_that_needs_one_is_named(self, nozzle, named):
        case = _Case(_status(AMS_PETG, [_vt("PLA", 254)], dual=True), skip_filament_check=True)
        case.scheduler._creator_filament_scope = AsyncMock(return_value=NO_PLA)
        blocked = await case._call("_blocked_for_print_anyway", 1, case.item, [{**PETG_RED, "nozzle_id": nozzle}])
        assert bool(blocked) is named

    @pytest.mark.parametrize("dual", [False, True])
    async def test_a_blocked_ams_tray_is_not_named_for_it(self, dual):
        """Both blocked: the spool the job would print from is named, not the tray it never uses."""
        ams = [{"id": "0", "tray": [{"id": "0", "tray_type": "ABS", "tray_info_idx": "", "tray_color": "00FF00FF"}]}]
        holders = [_vt("PLA", 254), _vt("ASA", 255)] if dual else [_vt("PLA")]
        required = ({**PETG_RED, "nozzle_id": 1},) if dual else (PETG_RED,)
        case = _Case(_status(ams, holders, dual=dual), required=required, skip_filament_check=True)
        blocked = tuple(FilamentRule("material", material) for material in ("PLA", "ABS", "ASA"))
        scope = FilamentScope((GroupFilamentPolicy("Friends", "block", blocked),))
        case.scheduler._creator_filament_scope = AsyncMock(return_value=scope)
        answer = (await case.ensure())[1]
        assert answer.reason == spool_hold_message([{"type": "PLA"}])
        assert answer.held_by == '"External spool only"'

    async def test_a_spool_loaded_later_fills_the_gap(self):
        """Queued with one external spool loaded, then the second one joins it."""
        required = ({**PETG_RED, "nozzle_id": 0}, {**PETG_RED, "slot_id": 2, "type": "PLA", "nozzle_id": 1})
        case = _Case(
            _status(AMS_PETG, [_vt("ABS", 255)], dual=True),
            required=required,
            skip_filament_check=True,
            ams_mapping="[255, -1]",
        )
        mapping, answer, _ = await case.ensure()
        assert mapping == [255, -1]
        assert isinstance(answer, FilamentScopeHold)

        case.status = _status(AMS_PETG, [_vt("ABS", 254), _vt("ABS", 255)], dual=True)
        assert (await case.ensure())[:2] == ([255, 254], None)
        assert await case._call("_claimed_scope_violation", case.item) is None

    async def test_a_gap_is_left_alone_without_the_flag(self):
        required = (PETG_RED, {**PETG_RED, "slot_id": 2})
        status = _status(AMS_PETG, [_vt("PETG")])
        case = _Case(
            status, required=required, skip_filament_check=True, ams_mapping="[254, -1]", external_spool_only=False
        )
        assert (await case.ensure())[:2] == ([254, -1], None)

    async def test_more_filaments_than_spools_are_held(self):
        required = (PETG_RED, {**PETG_RED, "slot_id": 2, "type": "PLA"})
        case = _Case(_status(AMS_PETG, [_vt("PETG")]), required=required, skip_filament_check=True)
        assert isinstance((await case.ensure())[1], FilamentScopeHold)


class TestClaimedForDispatch:
    """The last look, on the row as it is after any edit made during the pass."""

    @pytest.mark.parametrize(("mapping", "held"), [("[254]", False), ("[0]", True), ("[-1]", True), (None, True)])
    async def test_only_an_external_spool_goes_out(self, mapping, held):
        case = _Case(_status(AMS_PETG, [_vt("PETG")]), ams_mapping=mapping)
        assert bool(await case._call("_claimed_scope_violation", case.item)) is held

    async def test_a_job_without_the_flag_is_not_asked(self):
        case = _Case(_status(AMS_PETG, [_vt("PETG")]), ams_mapping="[0]", external_spool_only=False)
        assert await case._call("_claimed_scope_violation", case.item) is None


class TestAnyPrinterOfAModel:
    async def _find(self, ctx, statuses, *, connected=True, overrides=None, external_only=True):
        scheduler = PrintScheduler()
        holds: dict = {}
        with (
            _pin(statuses),
            patch(
                "backend.app.services.print_scheduler.printer_manager.is_connected", MagicMock(return_value=connected)
            ),
            patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
        ):
            async with ctx.session_maker() as db:
                found = await scheduler._find_idle_printer_for_model(
                    db,
                    "X1C",
                    set(),
                    ["PETG"],
                    filament_overrides=overrides,
                    external_only=external_only,
                    holds_out=holds,
                )
        return found, holds

    ONLY_2 = {1: _status(AMS_PETG, [_vt(None)]), 2: _status([], [_vt("PETG")]), 3: _status(AMS_PETG, [_vt("PLA")])}

    async def test_picks_the_printer_with_it_on_the_external_spool(self, queue_db):
        assert (await self._find(queue_db, self.ONLY_2))[0] == (2, None)
        assert (await self._find(queue_db, self.ONLY_2, external_only=False))[0] == (1, None)

    @pytest.mark.parametrize("force", [None, True, False])
    @pytest.mark.parametrize("connected", [True, False])
    async def test_waits_and_says_where_when_none_has(self, queue_db, connected, force):
        """Also for a switched-off printer, which would otherwise be powered on for nothing."""
        overrides = (
            None
            if force is None
            else [{"slot_id": 1, "type": "PETG", "color": "#FF0000", "force_color_match": force, "external_only": True}]
        )
        statuses = {pid: _status(AMS_PETG, [_vt("PLA")]) for pid in (1, 2, 3)}
        (printer_id, reason), holds = await self._find(queue_db, statuses, connected=connected, overrides=overrides)
        assert printer_id is None
        assert "PETG" in reason
        assert WHERE in reason
        assert all(f.external for filaments in holds.values() for f in filaments)
        assert holds

    @pytest.mark.parametrize("force", [True, False])
    async def test_the_colour_counts_on_the_external_spool_only(self, queue_db, force):
        overrides = [{"slot_id": 1, "type": "PETG", "color": "#FF0000", "force_color_match": force}]
        statuses = {
            1: _status(AMS_PETG, [_vt("PETG", color="0000FFFF")]),
            2: _status(AMS_PETG, [_vt("PETG", color="0000FFFF")]),
            3: _status([], [_vt("PETG")]),
        }
        assert (await self._find(queue_db, statuses, overrides=overrides))[0] == (3, None)

    def test_the_winning_version_brings_its_own_flag(self):
        item = PrintQueueItem(id=1, external_spool_only=False)
        variant = SimpleNamespace(
            library_file_id=4,
            library_file=None,
            target_model="A1",
            plate_id=1,
            ams_mapping=None,
            nozzle_mapping=None,
            nozzle_rack_choice=None,
            filament_overrides=None,
            required_filament_types=None,
            clears_plate=False,
            external_spool_only=True,
        )
        candidate = _ModelCandidate("A1", "A1", None, None, variant=variant, external_spool_only=True)
        PrintScheduler()._resolve_variant(item, candidate)
        assert item.external_spool_only is True


class TestQueuePass:
    """A whole pass, with only the hardware faked."""

    async def _run(self, ctx, statuses, item_id):
        scheduler = PrintScheduler()
        launched = MagicMock()
        module = "backend.app.services.print_scheduler"
        waiting = "backend.app.services.notification_service.notification_service"
        async with ctx.session_maker() as db:
            item = await db.get(PrintQueueItem, item_id)
            key = (None, item.library_file_id, item.plate_id)
        requirements = {key: [dict(PETG_RED)]}

        async def required(db, item):
            from_file = requirements[(item.archive_id, item.library_file_id, item.plate_id)]
            return [{**r, "external_only": True} for r in from_file]

        with ExitStack() as stack:
            for p in (
                _pin(statuses),
                patch(f"{module}.async_session", ctx.session_maker),
                patch("backend.app.core.database.async_session", ctx.session_maker),
                patch(f"{module}.printer_manager.is_connected", MagicMock(return_value=True)),
                patch(f"{module}.ha_sensor_manager.blocked_printers", AsyncMock(return_value={})),
                patch(f"{module}.compute_deficit_for_queue_item", AsyncMock(return_value=[])),
                patch(f"{waiting}.on_queue_job_waiting", AsyncMock()),
                patch(f"{waiting}.on_queue_job_assigned", AsyncMock()),
                patch.object(scheduler, "_is_printer_idle", MagicMock(return_value=True)),
                patch.object(scheduler, "_check_auto_drying", AsyncMock()),
                patch.object(scheduler, "_get_filament_requirements", AsyncMock(side_effect=required)),
                patch.object(scheduler, "_launch_uploads", launched),
            ):
                stack.enter_context(p)
            await scheduler.check_queue()
        return launched, await _get_item(ctx, item_id)

    async def test_any_printer_waits_then_goes_where_the_spool_is(self, queue_db):
        item_id = await _add_item(
            queue_db, external_spool_only=True, plate_id=1, required_filament_types=json.dumps(["PETG"])
        )
        statuses = {pid: _status(AMS_PETG, [_vt(None)]) for pid in (1, 2, 3)}

        launched, item = await self._run(queue_db, statuses, item_id)
        launched.assert_not_called()
        assert (item.status, item.printer_id) == ("pending", None)
        assert WHERE in item.waiting_reason

        statuses[3] = _status(AMS_PETG, [_vt("PETG")])
        launched, item = await self._run(queue_db, statuses, item_id)
        launched.assert_called_once()
        assert (item.printer_id, json.loads(item.ams_mapping)) == (3, [254])

    async def test_a_pinned_job_waits_and_says_why(self, queue_db):
        item_id = await _add_item(queue_db, external_spool_only=True, plate_id=1, printer_id=1, target_model=None)
        launched, item = await self._run(queue_db, {1: _status(AMS_PETG, [_vt(None)])}, item_id)
        launched.assert_not_called()
        assert item.status == "pending"
        assert item.ams_mapping is None
        assert WHERE in item.waiting_reason
