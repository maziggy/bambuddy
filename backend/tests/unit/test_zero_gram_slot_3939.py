"""A filament the slice weighs at 0.00 g but the slicer marks used (#3939).

An X2D plate used a PLA-S support filament for 1.56 mm, which slice_info
weighs as ``used_g="0.00"`` while marking it ``directly_used="true"``. The
queue left the slot out of its AMS mapping, the printer reported "Failed to
get AMS mapping table", the firmware cleared the support tray, and the
remain% fallback charged that tray 51% -> 0%: 255 g of a 500 g spool.
"""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.filament_requirements import extract_filament_requirements
from backend.app.services.usage_tracker import _track_from_3mf
from backend.app.utils.threemf_tools import extract_filament_usage_from_3mf, fed_slots

SUPPORT_PLATE = (
    '<filament id="1" type="PLA" color="#FFFFFF" used_g="5.58" used_m="1.76" directly_used="true"/>'
    '<filament id="6" type="PLA-S" color="#FFFFFF" used_g="0.00" used_m="0.00" '
    'used_for_object="false" used_for_support="true" directly_used="true"/>'
)


def _write_3mf(path: Path, filaments: str) -> None:
    config = (
        '<?xml version="1.0" encoding="utf-8"?><config><plate><metadata key="index" value="1"/>'
        f"{filaments}</plate></config>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/slice_info.config", config)


class TestRequirementsKeepAZeroGramFilamentTheSlicerUses:
    def test_a_support_filament_at_0_g_is_required(self, tmp_path: Path):
        f = tmp_path / "plate.3mf"
        _write_3mf(f, SUPPORT_PLATE)

        reqs = extract_filament_requirements(f, plate_id=1)

        assert [r["slot_id"] for r in reqs] == [1, 6]
        assert reqs[1]["type"] == "PLA-S"
        assert reqs[1]["used_grams"] == 0.0

    @pytest.mark.parametrize("flag", ["directly_used", "used_for_object", "used_for_support"])
    def test_any_one_used_flag_is_enough(self, tmp_path: Path, flag: str):
        f = tmp_path / "plate.3mf"
        _write_3mf(f, f'<filament id="2" type="PLA" color="#000000" used_g="0.00" {flag}="true"/>')

        assert [r["slot_id"] for r in extract_filament_requirements(f, plate_id=1)] == [2]

    def test_a_0_g_filament_the_slicer_does_not_mark_used_is_still_dropped(self, tmp_path: Path):
        f = tmp_path / "plate.3mf"
        _write_3mf(
            f,
            '<filament id="1" type="PLA" color="#FFFFFF" used_g="3.0"/>'
            '<filament id="2" type="PETG" color="#FF0000" used_g="0" used_m="0"/>'
            '<filament id="3" type="ABS" color="#00FF00" used_g="0.00" '
            'used_for_object="false" used_for_support="false" directly_used="false"/>',
        )

        assert [r["slot_id"] for r in extract_filament_requirements(f, plate_id=1)] == [1]


class TestUsageCarriesTheSlicersMark:
    @pytest.mark.parametrize("plate_id", [1, None])
    def test_each_entry_says_whether_the_slicer_uses_it(self, tmp_path: Path, plate_id):
        f = tmp_path / "plate.3mf"
        _write_3mf(f, SUPPORT_PLATE + '<filament id="3" type="ABS" color="#00FF00" used_g="0.00"/>')

        usage = extract_filament_usage_from_3mf(f, plate_id)

        assert [(u["slot_id"], u["slicer_used"]) for u in usage] == [(1, True), (6, True), (3, False)]

    def test_fed_slots_are_the_weighed_and_the_marked(self):
        usage = [
            {"slot_id": 1, "used_g": 5.58, "slicer_used": True},
            {"slot_id": 3, "used_g": 0.0, "slicer_used": False},
            {"slot_id": 6, "used_g": 0.0, "slicer_used": True},
        ]

        assert [u["slot_id"] for u in fed_slots(usage)] == [1, 6]

    def test_a_slice_that_weighs_nothing_feeds_nothing_it_can_tell(self):
        assert fed_slots([{"slot_id": 1, "used_g": 0.0, "slicer_used": True}]) == []


def _state(ams_data=(), tray_change_log=(), total_layers=0):
    state = MagicMock()
    state.raw_data = {"ams": list(ams_data)}
    state.progress = 100
    state.layer_num = total_layers
    state.total_layers = total_layers
    state.tray_now = 255
    state.tray_change_log = list(tray_change_log)
    state.spool_change_log = []
    return state


def _pm(state):
    pm = MagicMock()
    pm.get_status.return_value = state
    return pm


def _spool(id, label_weight=1000):
    spool = MagicMock()
    spool.id = id
    spool.label_weight = label_weight
    spool.weight_used = 0
    spool.cost_per_kg = None
    spool.material = "PLA"
    spool.rgba = None
    return spool


async def _charge_in_memory(_db, spool, grams):
    spool.weight_used = (spool.weight_used or 0) + grams
    return True


async def _track(usage, *, ams_mapping, state, spools, plate_id=None):
    """Run the built-in 3MF path; ``spools`` maps (ams_id, tray_id) -> spool."""
    archive = MagicMock()
    archive.file_path = "archives/test.3mf"
    by_id = {s.id: s for s in spools.values()}
    calls = {"n": 0}

    async def _execute(stmt, *_a, **_k):
        calls["n"] += 1
        if calls["n"] == 1:
            return MagicMock(scalar_one_or_none=MagicMock(return_value=archive))
        if calls["n"] == 2:
            return MagicMock(scalar_one_or_none=MagicMock(return_value=None))
        spool_id = stmt.compile().params.get("id_1")
        return MagicMock(scalar_one_or_none=MagicMock(return_value=by_id.get(spool_id)))

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)
    handled: set[tuple[int, int]] = set()
    with (
        patch("backend.app.core.config.settings") as mock_settings,
        patch("backend.app.utils.threemf_tools.extract_filament_usage_from_3mf", return_value=usage),
        patch("backend.app.utils.threemf_tools.extract_layer_filament_usage_from_3mf", return_value=None),
        patch("backend.app.services.usage_tracker._charge_spool", _charge_in_memory),
    ):
        mock_path = MagicMock()
        mock_path.exists.return_value = True
        mock_settings.base_dir.__truediv__ = MagicMock(return_value=mock_path)

        results = await _track_from_3mf(
            printer_id=1,
            archive_id=47,
            status="completed",
            print_name="PassthroughTreeV2(2)_plate_1",
            handled_trays=handled,
            printer_manager=_pm(state),
            db=db,
            ams_mapping=ams_mapping,
            spool_assignments={key: s.id for key, s in spools.items()},
            plate_id=plate_id,
        )
    return results, handled


REAL = {"slot_id": 1, "used_g": 5.58, "type": "PLA", "color": "#FFFFFF", "slicer_used": True}
SUPPORT = {"slot_id": 2, "used_g": 0.0, "type": "PLA-S", "color": "#FFFFFF", "slicer_used": True}


class TestA0GramSlotSettlesItsTray:
    @pytest.mark.asyncio
    async def test_the_mapped_tray_of_a_0_g_slot_is_handled_and_charged_nothing(self):
        results, handled = await _track(
            [REAL, SUPPORT],
            ams_mapping=[0, 1],
            state=_state(),
            spools={(0, 0): _spool(5), (0, 1): _spool(13)},
        )

        assert [(r["tray_id"], r["weight_used"]) for r in results] == [(0, 5.6)]
        # The support tray is settled, so the remain% fallback leaves it alone.
        assert (0, 1) in handled

    @pytest.mark.asyncio
    async def test_a_0_g_slot_the_slicer_does_not_mark_is_left_to_the_fallback(self):
        unmarked = {**SUPPORT, "slicer_used": False}

        _, handled = await _track(
            [REAL, unmarked],
            ams_mapping=[0, 1],
            state=_state(),
            spools={(0, 0): _spool(5), (0, 1): _spool(13)},
        )

        assert (0, 1) not in handled

    @pytest.mark.asyncio
    async def test_a_slice_that_weighs_nothing_leaves_its_trays_to_the_fallback(self):
        _, handled = await _track(
            [{**REAL, "used_g": 0.0}, SUPPORT],
            ams_mapping=[0, 1],
            state=_state(),
            spools={(0, 0): _spool(5), (0, 1): _spool(13)},
        )

        assert handled == set()


class TestAWeighedSlotBesideASupportSlotIsNotASingleFilamentPrint:
    @pytest.mark.asyncio
    async def test_the_support_trays_loads_take_none_of_the_weighed_slots_grams(self):
        # Tray 0 prints, the support tray 1 is loaded for layers 8-9, then 0
        # again. One weighed slot alone would split its grams over that log.
        real = {**REAL, "used_g": 10.0}

        results, handled = await _track(
            [real, SUPPORT],
            ams_mapping=[0, 1],
            state=_state(tray_change_log=[(0, 0), (1, 8), (0, 10)], total_layers=100),
            spools={(0, 0): _spool(5), (0, 1): _spool(13)},
        )

        assert [(r["spool_id"], r["weight_used"]) for r in results] == [(5, 10.0)]
        assert (0, 1) in handled

    @pytest.mark.asyncio
    async def test_a_backup_switch_of_the_weighed_slot_still_splits(self):
        # Tray 0 ran out at layer 50 and the AMS went on from tray 2, which no
        # slot is mapped to: that slot's grams are split over both trays.
        real = {**REAL, "used_g": 10.0}

        results, _ = await _track(
            [real, SUPPORT],
            ams_mapping=[0, 1],
            state=_state(tray_change_log=[(0, 0), (1, 8), (0, 10), (2, 50)], total_layers=100),
            spools={(0, 0): _spool(5), (0, 1): _spool(13), (0, 2): _spool(7)},
        )

        by_spool = {r["spool_id"]: r["weight_used"] for r in results}
        assert set(by_spool) == {5, 7}
        assert by_spool[5] + by_spool[7] == pytest.approx(10.0, abs=0.11)

    @pytest.mark.asyncio
    async def test_a_0_g_slot_moved_by_a_backup_switch_still_settles_its_tray(self):
        # The support tray 1 ran out on its first load and the AMS went on
        # from tray 3: the support slot has a change list of its own, which
        # weighs nothing to split.
        real = {**REAL, "used_g": 10.0}

        results, handled = await _track(
            [real, SUPPORT],
            ams_mapping=[0, 1],
            state=_state(tray_change_log=[(0, 0), (1, 8), (3, 9), (0, 10)], total_layers=100),
            spools={(0, 0): _spool(5), (0, 1): _spool(13), (0, 3): _spool(7)},
        )

        assert [(r["spool_id"], r["weight_used"]) for r in results] == [(5, 10.0)]
        assert (0, 1) in handled


class TestReviewVariants:
    @pytest.mark.asyncio
    async def test_a_0_g_row_of_one_plate_does_not_claim_the_slot_another_plate_weighs(self):
        # Plate unknown: every plate's rows are listed, plate 1's 0 g support
        # row for slot 2 ahead of plate 2's 20 g of it.
        usage = [REAL, SUPPORT, {**SUPPORT, "used_g": 20.0}]

        results, _ = await _track(
            usage,
            ams_mapping=[0, 1],
            state=_state(),
            spools={(0, 0): _spool(5), (0, 1): _spool(13)},
        )

        assert sorted((r["spool_id"], r["weight_used"]) for r in results) == [(5, 5.6), (13, 20.0)]

    @pytest.mark.asyncio
    async def test_without_a_mapping_the_weighed_slot_still_goes_to_the_tray_the_printer_fed(self):
        # No mapping from anywhere: the single weighed slot takes the tray the
        # printer reports feeding from, as before the support slot was counted.
        # Tray 0 is loaded too, so a guess by position would pick it.
        state = _state(
            ams_data=[
                {
                    "id": 0,
                    "tray": [{"id": 0, "tray_type": "PLA", "remain": 50}, {"id": 2, "tray_type": "PLA", "remain": 50}],
                }
            ]
        )
        state.tray_now = 2

        results, _ = await _track(
            [REAL, SUPPORT],
            ams_mapping=None,
            state=state,
            spools={(0, 0): _spool(5), (0, 2): _spool(9)},
        )

        assert [(r["spool_id"], r["tray_id"]) for r in results] == [(9, 2)]


class TestSpoolmanReviewVariants:
    def test_tray_state_names_the_weighed_slots_tray_despite_the_support_loads(self):
        from backend.app.services.spoolman_tracking import _single_slot_tray_from_state

        state = SimpleNamespace(tray_change_log=[(2, 0), (0, 5), (2, 6)], tray_now=255, raw_data={})

        assert _single_slot_tray_from_state(state, [REAL, SUPPORT], 2) == (1, 2)

    def test_a_single_filament_print_still_declines_on_a_switch(self):
        from backend.app.services.spoolman_tracking import _single_slot_tray_from_state

        state = SimpleNamespace(tray_change_log=[(2, 0), (0, 50)], tray_now=255, raw_data={})

        assert _single_slot_tray_from_state(state, [REAL], 2) is None

    @pytest.mark.asyncio
    async def test_partial_usage_does_not_split_the_weighed_slot_over_the_support_loads(self):
        from backend.app.services.spoolman_tracking import _report_partial_usage

        tracking = SimpleNamespace(
            archive_id=47,
            filament_usage=[{**REAL, "used_g": 10.0}, SUPPORT],
            ams_trays={
                0: {"tray_uuid": "A" * 32, "tray_type": "PLA"},
                1: {"tray_uuid": "B" * 32, "tray_type": "PLA-S"},
            },
            slot_to_tray=[0, 1],
            tray_remain_start={},
            layer_usage=None,
            filament_properties={},
        )
        client = AsyncMock()
        client.find_spool_by_tag = AsyncMock(
            side_effect=lambda tag, *a, **k: {"id": {"A" * 32: 8, "B" * 32: 7}[tag], "filament": {}}
        )
        client.use_spool = AsyncMock()
        printer_manager = MagicMock()
        printer_manager.get_status.return_value = SimpleNamespace(
            tray_change_log=[(0, 0), (1, 8), (0, 10)], total_layers=100, layer_num=50, progress=50, raw_data={}
        )
        with (
            patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
            patch(
                "backend.app.services.spoolman_tracking._get_spoolman_client_with_fallback",
                AsyncMock(return_value=client),
            ),
            patch("backend.app.services.spoolman_tracking._get_printer_serial", AsyncMock(return_value="SERIAL")),
            patch("backend.app.services.spoolman_tracking._apply_spool_colors_to_archive", AsyncMock()),
            patch("backend.app.services.printer_manager.printer_manager", printer_manager),
        ):
            await _report_partial_usage(printer_id=1, tracking=tracking)

        assert set(_charges(client)) == {8}


class _AsyncCtx:
    def __init__(self, db):
        self._db = db

    async def __aenter__(self):
        return self._db

    async def __aexit__(self, *_):
        return False


async def _spoolman_report(usage, *, tray_change_log=(), ams_trays=None, remain_start=None, remain_now=None):
    """Run Spoolman's report_usage; returns the client to read its charges."""
    from backend.app.services.spoolman_tracking import report_usage

    tracking = SimpleNamespace(
        filament_usage=usage,
        ams_trays=ams_trays
        or {
            0: {"tray_uuid": "A" * 32, "tag_uid": "", "tray_type": "PLA"},
            1: {"tray_uuid": "B" * 32, "tag_uid": "", "tray_type": "PLA-S"},
        },
        slot_to_tray=[0, 1],
        tray_remain_start=remain_start or {"0-1": {"remain": 51, "tray_uuid": ""}},
        layer_usage={},
        filament_properties={},
    )
    db = AsyncMock()
    select_result = MagicMock()
    select_result.scalar_one_or_none.return_value = tracking
    db.execute = AsyncMock(return_value=select_result)
    db.delete = AsyncMock()
    db.commit = AsyncMock()

    client = AsyncMock()

    async def _find_spool_by_tag(tag):
        return {"id": {"A" * 32: 8, "C" * 32: 9}.get(tag, 7), "filament": {}}

    client.find_spool_by_tag = AsyncMock(side_effect=_find_spool_by_tag)
    client.use_spool = AsyncMock()
    client.get_spool = AsyncMock(return_value={"filament": {"weight": 500.0}})

    printer_manager = MagicMock()
    printer_manager.get_status.return_value = SimpleNamespace(
        tray_change_log=list(tray_change_log),
        total_layers=100,
        layer_num=100,
        raw_data={
            "ams": [
                {
                    "id": 0,
                    "tray": remain_now
                    or [
                        {"id": 0, "tray_uuid": "A" * 32, "remain": 80, "tray_type": "PLA"},
                        # Cleared by the firmware: no reading, but 0 to the fallback.
                        {"id": 1, "tray_uuid": "", "remain": 0, "tray_type": "", "tray_color": ""},
                    ],
                }
            ]
        },
    )

    with (
        patch("backend.app.services.spoolman_tracking.async_session", lambda: _AsyncCtx(db)),
        patch("backend.app.api.routes.settings.get_setting", AsyncMock(return_value="true")),
        patch(
            "backend.app.services.spoolman_tracking._get_spoolman_client_with_fallback",
            AsyncMock(return_value=client),
        ),
        patch("backend.app.services.spoolman_tracking._get_printer_serial", AsyncMock(return_value="SERIAL")),
        patch(
            "backend.app.services.spoolman_tracking._resolve_spool_id_via_slot_assignment",
            AsyncMock(side_effect=lambda pid, ams, tray: {(0, 0): 8, (0, 1): 7}.get((ams, tray))),
        ),
        patch("backend.app.services.printer_manager.printer_manager", printer_manager),
    ):
        await report_usage(printer_id=1, archive_id=47)
    return client


def _charges(client) -> dict[int, float]:
    out: dict[int, float] = {}
    for call in client.use_spool.await_args_list:
        spool_id, grams = call.args[0], call.args[1]
        out[spool_id] = out.get(spool_id, 0) + grams
    return out


class TestSpoolmanSettlesA0GramSlotsTray:
    @pytest.mark.asyncio
    async def test_the_cleared_support_tray_is_not_charged_its_start_remain(self):
        client = await _spoolman_report([REAL, SUPPORT])

        assert _charges(client) == {8: pytest.approx(5.58)}

    @pytest.mark.asyncio
    async def test_a_0_g_slot_the_slicer_does_not_mark_is_left_to_the_fallback(self):
        client = await _spoolman_report([REAL, {**SUPPORT, "slicer_used": False}])

        # The fallback still reads the tray, as before #3939.
        assert _charges(client)[7] == pytest.approx(255.0)

    @pytest.mark.asyncio
    async def test_the_support_trays_loads_take_none_of_the_weighed_slots_grams(self):
        client = await _spoolman_report(
            [{**REAL, "used_g": 10.0}, SUPPORT],
            tray_change_log=[(0, 0), (1, 8), (0, 10)],
            remain_start={"0-1": {"remain": 51, "tray_uuid": "B" * 32}},
            remain_now=[
                {"id": 0, "tray_uuid": "A" * 32, "remain": 80, "tray_type": "PLA"},
                {"id": 1, "tray_uuid": "B" * 32, "remain": 51, "tray_type": "PLA-S"},
            ],
        )

        assert _charges(client) == {8: pytest.approx(10.0)}

    @pytest.mark.asyncio
    async def test_a_slice_that_weighs_nothing_leaves_its_trays_to_the_fallback(self):
        client = await _spoolman_report([{**REAL, "used_g": 0.0}, SUPPORT])

        assert _charges(client)[7] == pytest.approx(255.0)

    @pytest.mark.asyncio
    async def test_a_backup_switch_of_the_weighed_slot_still_splits(self):
        trays = {
            0: {"tray_uuid": "A" * 32, "tag_uid": "", "tray_type": "PLA"},
            1: {"tray_uuid": "B" * 32, "tag_uid": "", "tray_type": "PLA-S"},
            2: {"tray_uuid": "C" * 32, "tag_uid": "", "tray_type": "PLA"},
        }
        client = await _spoolman_report(
            [{**REAL, "used_g": 10.0}, SUPPORT],
            tray_change_log=[(0, 0), (1, 8), (0, 10), (2, 50)],
            ams_trays=trays,
            remain_start={"0-1": {"remain": 51, "tray_uuid": "B" * 32}},
            remain_now=[
                {"id": 0, "tray_uuid": "A" * 32, "remain": 0, "tray_type": "PLA"},
                {"id": 1, "tray_uuid": "B" * 32, "remain": 51, "tray_type": "PLA-S"},
                {"id": 2, "tray_uuid": "C" * 32, "remain": 90, "tray_type": "PLA"},
            ],
        )

        charges = _charges(client)
        assert set(charges) == {8, 9}
        assert charges[8] + charges[9] == pytest.approx(10.0, abs=0.11)

    @pytest.mark.asyncio
    async def test_a_0_g_slot_moved_by_a_backup_switch_still_settles_its_tray(self):
        trays = {
            0: {"tray_uuid": "A" * 32, "tag_uid": "", "tray_type": "PLA"},
            1: {"tray_uuid": "", "tag_uid": "", "tray_type": "PLA-S"},
            3: {"tray_uuid": "C" * 32, "tag_uid": "", "tray_type": "PLA-S"},
        }
        client = await _spoolman_report(
            [{**REAL, "used_g": 10.0}, SUPPORT],
            tray_change_log=[(0, 0), (1, 8), (3, 9), (0, 10)],
            ams_trays=trays,
        )

        assert _charges(client) == {8: pytest.approx(10.0)}
