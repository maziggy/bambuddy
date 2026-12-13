"""Each spool remembers when it was last dried (#2863).

An AMS drying cycle that ran at least half its length stamps every spool
assigned to that AMS, in whichever inventory holds the slot assignments. The
date can also be set by hand, which clears the temperature and hours that
described the AMS cycle.
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.api.routes._spoolman_helpers import _map_spoolman_spool
from backend.app.models.settings import Settings
from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
from backend.app.services.bambu_mqtt import DryingCycleEnd
from backend.app.services.spool_drying import record_drying_cycle

FULL_CYCLE = DryingCycleEnd(
    ams_id=0, remaining_minutes=1, peak_minutes=480, start_seen=True, target_temp=55, target_hours=8
)
SHORT_CYCLE = DryingCycleEnd(
    ams_id=0, remaining_minutes=470, peak_minutes=480, start_seen=True, target_temp=55, target_hours=8
)


async def _assign(db: AsyncSession, printer_id: int, ams_id: int, tray_id: int) -> Spool:
    spool = Spool(material="PLA", rgba="FF0000FF")
    db.add(spool)
    await db.flush()
    db.add(SpoolAssignment(spool_id=spool.id, printer_id=printer_id, ams_id=ams_id, tray_id=tray_id))
    await db.commit()
    return spool


@pytest.fixture
def no_broadcast():
    with patch("backend.app.core.websocket.ws_manager.broadcast", AsyncMock()) as broadcast:
        yield broadcast


class TestBuiltInInventory:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_full_cycle_stamps_only_the_spools_in_that_ams(self, printer_factory, db_session, no_broadcast):
        printer = await printer_factory(name="H2D")
        in_ams = [await _assign(db_session, printer.id, 0, tray) for tray in (0, 1)]
        other_ams = await _assign(db_session, printer.id, 1, 0)

        assert await record_drying_cycle(db_session, printer.id, FULL_CYCLE) == 2

        for spool in in_ams:
            await db_session.refresh(spool)
            assert spool.last_dried_at is not None
            assert spool.last_dried_temp == 55
            assert spool.last_dried_hours == 8.0
        await db_session.refresh(other_ams)
        assert other_ams.last_dried_at is None
        no_broadcast.assert_awaited_once_with({"type": "inventory_changed"})

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_cycle_stopped_early_keeps_the_earlier_drying(self, printer_factory, db_session, no_broadcast):
        printer = await printer_factory(name="H2D")
        spool = await _assign(db_session, printer.id, 0, 0)
        earlier = datetime(2026, 9, 1, 12, 0)
        spool.last_dried_at = earlier
        spool.last_dried_temp = 65
        spool.last_dried_hours = 12.0
        await db_session.commit()

        assert await record_drying_cycle(db_session, printer.id, SHORT_CYCLE) == 0

        await db_session.refresh(spool)
        assert spool.last_dried_at == earlier
        assert spool.last_dried_temp == 65
        no_broadcast.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_spoolman_mode_leaves_built_in_rows_alone(self, printer_factory, db_session, no_broadcast):
        """The built-in assignments are preserved while Spoolman is active
        (#2812); they do not describe what is in the AMS."""
        printer = await printer_factory(name="H2D")
        spool = await _assign(db_session, printer.id, 0, 0)
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        await db_session.commit()

        with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=None)):
            await record_drying_cycle(db_session, printer.id, FULL_CYCLE)

        await db_session.refresh(spool)
        assert spool.last_dried_at is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_hand_set_date_clears_temperature_and_hours(self, async_client: AsyncClient, db_session):
        spool = Spool(
            material="PLA",
            last_dried_at=datetime(2026, 9, 1, 12, 0),
            last_dried_temp=55,
            last_dried_hours=8.0,
        )
        db_session.add(spool)
        await db_session.commit()

        response = await async_client.patch(
            f"/api/v1/inventory/spools/{spool.id}", json={"last_dried_at": "2026-10-06T14:30:00+02:00"}
        )

        assert response.status_code == 200
        body = response.json()
        # Stored as UTC, the way every naive DateTime column holds it.
        assert body["last_dried_at"].startswith("2026-10-06T12:30:00")
        assert body["last_dried_temp"] is None
        assert body["last_dried_hours"] is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_null_clears_the_date(self, async_client: AsyncClient, db_session):
        spool = Spool(material="PLA", last_dried_at=datetime(2026, 9, 1, 12, 0), last_dried_temp=55)
        db_session.add(spool)
        await db_session.commit()

        response = await async_client.patch(f"/api/v1/inventory/spools/{spool.id}", json={"last_dried_at": None})

        assert response.status_code == 200
        assert response.json()["last_dried_at"] is None
        assert response.json()["last_dried_temp"] is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_unrelated_edit_keeps_the_record(self, async_client: AsyncClient, db_session):
        spool = Spool(material="PLA", last_dried_at=datetime(2026, 9, 1, 12, 0), last_dried_temp=55)
        db_session.add(spool)
        await db_session.commit()

        response = await async_client.patch(f"/api/v1/inventory/spools/{spool.id}", json={"note": "shelf 2"})

        assert response.status_code == 200
        assert response.json()["last_dried_at"].startswith("2026-09-01T12:00:00")
        assert response.json()["last_dried_temp"] == 55

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_bulk_set_date_clears_temperature_and_hours(self, async_client: AsyncClient, db_session):
        spools = [Spool(material="PLA", last_dried_temp=55, last_dried_hours=8.0) for _ in range(2)]
        db_session.add_all(spools)
        await db_session.commit()

        response = await async_client.post(
            "/api/v1/inventory/spools/bulk-update",
            json={"ids": [s.id for s in spools], "update": {"last_dried_at": "2026-10-06T12:30:00Z"}},
        )

        assert response.status_code == 200
        for spool in spools:
            await db_session.refresh(spool)
            assert spool.last_dried_at == datetime(2026, 10, 6, 12, 30)
            assert spool.last_dried_temp is None
            assert spool.last_dried_hours is None


class TestSpoolmanInventory:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_full_cycle_writes_the_extra_fields(self, printer_factory, db_session, no_broadcast):
        printer = await printer_factory(name="H2D")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        for tray, spool_id in ((0, 11), (1, 12)):
            db_session.add(
                SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=tray, spoolman_spool_id=spool_id)
            )
        db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=1, tray_id=0, spoolman_spool_id=13))
        await db_session.commit()
        client = MagicMock()
        client.merge_spool_extra = AsyncMock(return_value={})

        with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
            assert await record_drying_cycle(db_session, printer.id, FULL_CYCLE) == 2

        assert [c.args[0] for c in client.merge_spool_extra.call_args_list] == [11, 12]
        fields = client.merge_spool_extra.call_args.args[1]
        assert json.loads(fields["bambu_last_dried_temp"]) == "55"
        assert json.loads(fields["bambu_last_dried_hours"]) == "8.0"
        assert datetime.fromisoformat(json.loads(fields["bambu_last_dried_at"]))

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_one_failing_spool_does_not_skip_the_rest(self, printer_factory, db_session, no_broadcast):
        printer = await printer_factory(name="H2D")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        for tray, spool_id in ((0, 11), (1, 12)):
            db_session.add(
                SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=tray, spoolman_spool_id=spool_id)
            )
        await db_session.commit()
        client = MagicMock()
        client.merge_spool_extra = AsyncMock(side_effect=[RuntimeError("Spoolman down"), {}])

        with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
            assert await record_drying_cycle(db_session, printer.id, FULL_CYCLE) == 1

        assert client.merge_spool_extra.await_count == 2

    def test_mapping_reads_the_extra_fields(self):
        spool = {
            "id": 5,
            "filament": {"id": 1, "name": "PLA", "material": "PLA"},
            "extra": {
                "bambu_last_dried_at": json.dumps("2026-10-06T12:30:00"),
                "bambu_last_dried_temp": json.dumps("55"),
                "bambu_last_dried_hours": json.dumps("7.5"),
            },
        }
        mapped = _map_spoolman_spool(spool)
        assert mapped["last_dried_at"] == "2026-10-06T12:30:00"
        assert mapped["last_dried_temp"] == 55
        assert mapped["last_dried_hours"] == 7.5

    def test_mapping_reads_cleared_and_absent_fields_as_unknown(self):
        base = {"id": 5, "filament": {"id": 1, "name": "PLA", "material": "PLA"}}
        cleared = {
            **base,
            "extra": {
                "bambu_last_dried_at": json.dumps(""),
                "bambu_last_dried_temp": json.dumps(""),
                "bambu_last_dried_hours": json.dumps(""),
            },
        }
        for spool in (base, cleared):
            mapped = _map_spoolman_spool(spool)
            assert mapped["last_dried_at"] is None
            assert mapped["last_dried_temp"] is None
            assert mapped["last_dried_hours"] is None


AMS3H_CYCLE = DryingCycleEnd(
    ams_id=32,
    remaining_minutes=1,
    peak_minutes=720,
    start_seen=True,
    target_temp=65,
    target_hours=12,
    slots=(5, 7),
)


class TestRackAmsDriesOnlyItsZone:
    """An AMS 3H dries the two slots of its drying zone, not the unit (#3891)."""

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_only_the_dryer_slots_are_stamped(self, printer_factory, db_session, no_broadcast):
        printer = await printer_factory(name="H3C")
        dried = [await _assign(db_session, printer.id, 32, tray) for tray in (5, 7)]
        not_dried = await _assign(db_session, printer.id, 32, 0)

        assert await record_drying_cycle(db_session, printer.id, AMS3H_CYCLE) == 2

        for spool in dried:
            await db_session.refresh(spool)
            assert spool.last_dried_temp == 65
        await db_session.refresh(not_dried)
        assert not_dried.last_dried_at is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_unknown_dryer_slots_stamp_nothing(self, printer_factory, db_session, no_broadcast, caplog):
        printer = await printer_factory(name="H3C")
        spool = await _assign(db_session, printer.id, 32, 7)
        cycle = DryingCycleEnd(
            ams_id=32, remaining_minutes=1, peak_minutes=720, start_seen=True, target_temp=65, target_hours=12, slots=()
        )

        with caplog.at_level("INFO", logger="backend.app.services.spool_drying"):
            assert await record_drying_cycle(db_session, printer.id, cycle) == 0

        await db_session.refresh(spool)
        assert spool.last_dried_at is None
        no_broadcast.assert_not_awaited()
        assert "never reported which slots it dries" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_spoolman_writes_only_the_dryer_slots(self, printer_factory, db_session, no_broadcast):
        printer = await printer_factory(name="H3C")
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        for tray, spool_id in ((0, 20), (5, 21), (7, 22)):
            db_session.add(
                SpoolmanSlotAssignment(printer_id=printer.id, ams_id=32, tray_id=tray, spoolman_spool_id=spool_id)
            )
        await db_session.commit()
        client = MagicMock()
        client.merge_spool_extra = AsyncMock(return_value={})

        with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
            assert await record_drying_cycle(db_session, printer.id, AMS3H_CYCLE) == 2

        assert [c.args[0] for c in client.merge_spool_extra.call_args_list] == [21, 22]


NO_SPOOL = {"tray_type": "", "state": 9, "exists": False}


def _live_h3c(slots: dict[int, dict], inputs: dict[int, str]) -> MagicMock:
    """The H3C's live status at the end of the cycle: AMS 3H trays and external inputs 247-255."""
    state = MagicMock()
    state.raw_data = {
        "ams": [
            {
                "id": 32,
                "module_type": "n10a",
                "dry_zone_slots": [5, 7],
                "tray": [
                    {"id": str(slot), **slots.get(slot, {"tray_type": "PLA", "exists": True})} for slot in range(9)
                ],
            }
        ],
        "vt_tray": [{"id": str(vt), "tray_type": inputs.get(vt, "")} for vt in range(247, 256)],
    }
    return state


@pytest.fixture
def live_status():
    """Patches the printer's live status; set ``.return_value`` to a ``_live_h3c`` (None: no status)."""
    with patch(
        "backend.app.services.printer_manager.printer_manager.get_status", new=MagicMock(return_value=None)
    ) as get_status:
        yield get_status


class TestBypassFedSpools:
    """A spool in a drying-zone slot whose filament is fed through the hotend's bypass inlet (#3892).

    The printer reports the slot empty and the filament on the hotend's external
    input, so the spool is assigned to that input: ams_id 255, input 250 (hotend
    6, slot 6) stored as tray_id 5, input 248 (slot 8) as tray_id 3. Stamped only
    when the live status at the cycle's end still shows it fed that way.
    """

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_loaded_inputs_spool_is_stamped(self, printer_factory, db_session, no_broadcast, live_status):
        printer = await printer_factory(name="H3C")
        live_status.return_value = _live_h3c({5: NO_SPOOL}, {250: "TPU", 247: "PLA"})
        bypass = await _assign(db_session, printer.id, 255, 5)
        in_slot_8 = await _assign(db_session, printer.id, 32, 7)
        other_input = await _assign(db_session, printer.id, 255, 2)  # input 247, hotend 9: not in the dryer

        assert await record_drying_cycle(db_session, printer.id, AMS3H_CYCLE) == 2

        for spool in (bypass, in_slot_8):
            await db_session.refresh(spool)
            assert spool.last_dried_temp == 65
        await db_session.refresh(other_input)
        assert other_input.last_dried_at is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    @pytest.mark.parametrize(
        ("slots", "inputs"),
        [
            ({5: NO_SPOOL}, {}),  # the input reports no filament
            ({5: {"tray_type": "", "state": 11, "exists": True}}, {250: "TPU"}),  # a spool the AMS cannot identify
            ({5: {"tray_type": "PETG", "exists": True}}, {250: "TPU"}),  # the slot feeds its own filament
        ],
    )
    async def test_not_fed_through_the_bypass_is_not_stamped(
        self, printer_factory, db_session, no_broadcast, live_status, slots, inputs
    ):
        printer = await printer_factory(name="H3C")
        live_status.return_value = _live_h3c(slots, inputs)
        assigned_to_input = await _assign(db_session, printer.id, 255, 5)

        assert await record_drying_cycle(db_session, printer.id, AMS3H_CYCLE) == 0

        await db_session.refresh(assigned_to_input)
        assert assigned_to_input.last_dried_at is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_no_live_status_stamps_no_input(self, printer_factory, db_session, no_broadcast, live_status, caplog):
        printer = await printer_factory(name="H3C")
        assigned_to_input = await _assign(db_session, printer.id, 255, 5)
        in_slot_8 = await _assign(db_session, printer.id, 32, 7)

        with caplog.at_level("INFO", logger="backend.app.services.spool_drying"):
            assert await record_drying_cycle(db_session, printer.id, AMS3H_CYCLE) == 1

        await db_session.refresh(assigned_to_input)
        await db_session.refresh(in_slot_8)
        assert assigned_to_input.last_dried_at is None
        assert in_slot_8.last_dried_at is not None
        assert "no live status at the end of drying" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_slots_own_spool_wins(self, printer_factory, db_session, no_broadcast, live_status):
        """Slot 6 has its own spool, so input 250's is fed from somewhere else."""
        printer = await printer_factory(name="H3C")
        live_status.return_value = _live_h3c({5: NO_SPOOL}, {250: "TPU"})
        in_slot_6 = await _assign(db_session, printer.id, 32, 5)
        elsewhere = await _assign(db_session, printer.id, 255, 5)

        assert await record_drying_cycle(db_session, printer.id, AMS3H_CYCLE) == 1

        await db_session.refresh(in_slot_6)
        await db_session.refresh(elsewhere)
        assert in_slot_6.last_dried_at is not None
        assert elsewhere.last_dried_at is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_a_whole_unit_dryer_stamps_no_external_spool(self, printer_factory, db_session, no_broadcast):
        printer = await printer_factory(name="H2D")
        in_ams = await _assign(db_session, printer.id, 0, 0)
        external = await _assign(db_session, printer.id, 255, 1)

        assert await record_drying_cycle(db_session, printer.id, FULL_CYCLE) == 1

        await db_session.refresh(in_ams)
        await db_session.refresh(external)
        assert in_ams.last_dried_at is not None
        assert external.last_dried_at is None

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_spoolman_stamps_a_loaded_inputs_spool(self, printer_factory, db_session, no_broadcast, live_status):
        printer = await printer_factory(name="H3C")
        # Slot 6 has its own spool (21); slot 8 is empty and fed through input 248; input 250 is loaded too.
        live_status.return_value = _live_h3c({5: NO_SPOOL, 7: NO_SPOOL}, {250: "TPU", 248: "TPU", 247: "PLA"})
        db_session.add(Settings(key="spoolman_enabled", value="true"))
        for ams_id, tray, spool_id in ((32, 5, 21), (255, 5, 30), (255, 3, 31), (255, 2, 32)):
            db_session.add(
                SpoolmanSlotAssignment(printer_id=printer.id, ams_id=ams_id, tray_id=tray, spoolman_spool_id=spool_id)
            )
        await db_session.commit()
        client = MagicMock()
        client.merge_spool_extra = AsyncMock(return_value={})

        with patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)):
            assert await record_drying_cycle(db_session, printer.id, AMS3H_CYCLE) == 2
            # Input 248 unloaded at the end: only slot 6's own spool.
            live_status.return_value = _live_h3c({5: NO_SPOOL, 7: NO_SPOOL}, {250: "TPU"})
            assert await record_drying_cycle(db_session, printer.id, AMS3H_CYCLE) == 1

        # Slot 6's own spool (21) wins over input 250's (30); slot 8 has none, so input 248's (31).
        assert [c.args[0] for c in client.merge_spool_extra.call_args_list] == [21, 31, 21]
