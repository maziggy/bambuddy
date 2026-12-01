"""A spool's own preset wins over a Bambu tag's profile (#3514).

The AMS reads a Bambu tag and the firmware sets the slot to the tag's profile.
A spool given its own preset in the inventory lost it on every load: the tag
auto-assign and the re-read of a kept assignment sent only the K-profile. It is
now sent as a manual assign sends it, once per load, and only when it differs
from what the tag set.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.spool import Spool
from backend.app.models.spool_assignment import SpoolAssignment
from backend.app.services import tag_preset

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

UUID = "EB335968299543078925C71D83DA3864"
TAG_IDX = "GFA00"  # what the Bambu tag sets the slot to
PRESET = "PFUSdfae86e31579cb"  # the spool's own (cloud) preset


@pytest.fixture(autouse=True)
def _fresh_loads():
    tag_preset._seen.clear()
    yield
    tag_preset._seen.clear()


def _fake_cloud(filament_id: str):
    cloud = MagicMock()
    cloud.is_authenticated = True
    cloud.get_setting_detail = AsyncMock(return_value={"filament_id": filament_id, "name": "SUNLU PLA META"})
    cloud.close = AsyncMock()

    async def build(_db, _user):
        return cloud

    return build


def _tray(idx: str = TAG_IDX, *, loaded: bool = True) -> dict:
    if not loaded:
        return {"id": 0}
    return {
        "id": 0,
        "tray_uuid": UUID,
        "tag_uid": "7757EF0100000100",
        "tray_info_idx": idx,
        "tray_type": "PLA",
        "tray_sub_brands": "PLA Basic",
        "tray_color": "FF0000FF",
        "state": 11,
    }


def _status(ams_data):
    status = MagicMock()
    status.raw_data = {"ams": {"ams": ams_data}}
    status.nozzles = [MagicMock(nozzle_diameter="0.4")]
    status.ams_extruder_map = None
    status.state = "IDLE"
    status.kprofiles = []
    return status


async def _ams_change(printer_id: int, tray: dict, *, filament_id: str = "SUN20011", cloud=None) -> MagicMock:
    from backend.app.main import on_ams_change

    ams_data = [{"id": 0, "tray": [tray]}]
    client = MagicMock()
    client.ams_set_filament_setting.return_value = True
    client.extrusion_cali_sel.return_value = True
    status = _status(ams_data)
    with (
        patch("backend.app.main.printer_manager") as pm_main,
        patch("backend.app.services.printer_manager.printer_manager") as pm_inv,
        patch("backend.app.main.mqtt_relay") as relay,
        patch("backend.app.main.ws_manager") as ws,
        patch("backend.app.core.websocket.ws_manager") as core_ws,
        patch("backend.app.api.routes.cloud.build_authenticated_cloud", new=cloud or _fake_cloud(filament_id)),
    ):
        for pm in (pm_main, pm_inv):
            pm.get_printer.return_value = MagicMock(name="H2C", serial_number="0948BB540200427")
            pm.get_status.return_value = status
            pm.get_client.return_value = client
            pm.get_model.return_value = "H2C"
        relay.on_ams_change = AsyncMock()
        ws.send_printer_status = AsyncMock()
        ws.broadcast = AsyncMock()
        core_ws.broadcast = AsyncMock()
        await on_ams_change(printer_id, ams_data)
    client.announced = core_ws.broadcast.await_args_list
    return client


async def _spool(db_session: AsyncSession, *, preset: str | None = PRESET) -> Spool:
    row = Spool(
        material="PLA",
        subtype="Basic",
        brand="Bambu Lab",
        rgba="FF0000FF",
        label_weight=1000,
        weight_used=0,
        tray_uuid=UUID,
        slicer_filament=preset,
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


async def _kept(db_session: AsyncSession, printer_id: int, spool_id: int) -> None:
    db_session.add(
        SpoolAssignment(
            spool_id=spool_id,
            printer_id=printer_id,
            ams_id=0,
            tray_id=0,
            fingerprint_color="FF0000FF",
            fingerprint_type="PLA",
        )
    )
    await db_session.commit()


def _sent_idx(client: MagicMock) -> list[str]:
    return [c.kwargs["tray_info_idx"] for c in client.ams_set_filament_setting.call_args_list]


class TestKeptAssignment:
    async def test_a_reloaded_spool_gets_its_own_preset_back(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("SUN20011"))  # loaded, with its preset

        await _ams_change(printer.id, _tray(loaded=False))  # pulled out
        reloaded = await _ams_change(printer.id, _tray())  # back in: the tag's profile

        assert _sent_idx(reloaded) == ["SUN20011"]

    async def test_the_printers_answer_does_not_start_a_loop(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("SUN20011"))
        await _ams_change(printer.id, _tray(loaded=False))
        await _ams_change(printer.id, _tray())

        # The printer reports a calibration entry's id, not the one resolved.
        answer = await _ams_change(printer.id, _tray("P4d64437"))
        again = await _ams_change(printer.id, _tray("P4d64437"))

        assert _sent_idx(answer) == [] and _sent_idx(again) == []

    async def test_a_reread_tag_without_unloading_is_caught(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """Re-read RFID or a printer power cycle puts the tag's profile back with no
        empty report in between."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("SUN20011"))

        reread = await _ams_change(printer.id, _tray())

        assert _sent_idx(reread) == ["SUN20011"]

    async def test_a_restart_does_not_overwrite_the_slot(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """The first report after Bambuddy starts is not a load: a filament picked for
        the slot since, in the slicer or on the printer, stays."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)

        first = await _ams_change(printer.id, _tray("GFA05"))

        assert _sent_idx(first) == []

    async def test_a_reload_after_a_restart_is_a_load(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """First seen on the tag's profile after a restart: left as it is. Pulled out
        and loaded again, the same tag profile is a new load."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        assert _sent_idx(await _ams_change(printer.id, _tray())) == []

        await _ams_change(printer.id, _tray(loaded=False))
        reloaded = await _ams_change(printer.id, _tray())

        assert _sent_idx(reloaded) == ["SUN20011"]

    async def test_a_spool_loaded_into_a_slot_empty_since_the_restart_is_a_load(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """Pulled out, Bambuddy restarted, put back within the unlink grace: the
        assignment outlived the restart, and the slot was seen empty first."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray(loaded=False))  # the first report after the start

        inserted = await _ams_change(printer.id, _tray())

        assert _sent_idx(inserted) == ["SUN20011"]

    async def test_the_tags_own_profile_is_left_alone(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """The spool's preset is Bambu's own for the filament the tag sets."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session, preset="GFSA00")
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("GFA05"))

        client = await _ams_change(printer.id, _tray())

        assert _sent_idx(client) == []

    async def test_an_official_preset_off_the_naming_rule_is_the_tags_own(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """ "Bambu PLA Basic @BBL P1P" is GFSA04_10, Bambu's own preset for GFA00
        (#3387): it is the tag's profile, not a custom copy."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session, preset="GFSA04_10")
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("GFA05"), filament_id=TAG_IDX)

        client = await _ams_change(printer.id, _tray(), filament_id=TAG_IDX)

        assert _sent_idx(client) == []

    async def test_a_tuned_copy_of_the_tags_filament_is_sent(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """A custom copy of Bambu PLA Matte keeps its filament id GFA00: the
        printer can't tell it from the tag's profile, the preset can."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("GFA05"), filament_id=TAG_IDX)

        client = await _ams_change(printer.id, _tray(), filament_id=TAG_IDX)

        assert _sent_idx(client) == [TAG_IDX]
        sent = client.ams_set_filament_setting.call_args.kwargs
        assert sent["setting_id"] == PRESET
        # The slot card names the preset that was sent.
        from sqlalchemy import select

        from backend.app.models.slot_preset import SlotPresetMapping

        row = (
            await db_session.execute(
                select(SlotPresetMapping)
                .where(SlotPresetMapping.printer_id == printer.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert row.preset_id == PRESET

    async def test_the_slot_card_names_the_per_model_preset_sent(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """Spool #87's case: base preset Bambu PLA Matte (GFA01), and a tuned copy
        for the H2C 0.4 that shares its filament id. The copy is sent, and the
        slot card must name it, not the base."""
        from sqlalchemy import select

        from backend.app.models.slot_preset import SlotPresetMapping
        from backend.app.models.spool_filament_preset import SpoolFilamentPreset

        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session, preset="GFA01")
        db_session.add(
            SpoolFilamentPreset(
                spool_id=spool.id,
                printer_model="H2C",
                nozzle_diameter="0.4",
                slicer_filament=PRESET,
                slicer_filament_name="# Bambu PLA Matte @BBL H2C 0.4 nozzle (Custom)",
            )
        )
        await db_session.commit()
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("GFA05"), filament_id="GFA01")

        client = await _ams_change(printer.id, _tray("GFA01"), filament_id="GFA01")

        assert client.ams_set_filament_setting.call_args.kwargs["setting_id"] == PRESET
        # The pages are told to read the slot's row again, after it is committed.
        assert ({"type": "spool_assignment_changed", "printer_id": printer.id, "ams_id": 0, "tray_id": 0}) in [
            c.args[0] for c in client.announced
        ]
        row = (
            await db_session.execute(
                select(SlotPresetMapping)
                .where(SlotPresetMapping.printer_id == printer.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert (row.preset_id, row.preset_name) == (PRESET, "# Bambu PLA Matte @BBL H2C 0.4 nozzle (Custom)")

    async def test_a_spool_without_a_preset_keeps_the_tag(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session, preset=None)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("GFA05"))

        client = await _ams_change(printer.id, _tray())

        assert _sent_idx(client) == []


class TestTagAutoAssign:
    async def test_with_no_sign_in_the_earlier_lookup_is_used(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """Login on: a tag read acts for nobody. The preset was looked up before,
        on a manual assign with the user's own sign-in."""
        from backend.app.models.slicer_preset_resolution import SlicerPresetResolution

        printer = await printer_factory(name="H2C")
        await _spool(db_session)
        db_session.add(SlicerPresetResolution(preset_id=PRESET, tray_info_idx="SUN20011", sub_brand="SUNLU PLA META"))
        await db_session.commit()

        client = await _ams_change(printer.id, _tray(), cloud=AsyncMock(return_value=None))

        assert _sent_idx(client) == ["SUN20011"]

    async def test_an_auto_assigned_spool_gets_its_own_preset(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer = await printer_factory(name="H2C")
        await _spool(db_session)

        client = await _ams_change(printer.id, _tray())

        assert _sent_idx(client) == ["SUN20011"]


class TestUnits:
    async def test_an_unresolved_preset_sends_nothing(self, db_session: AsyncSession):
        """No sign-in for a cloud preset: a generic would replace the tag's real profile."""
        spool = await _spool(db_session)
        apply = AsyncMock(return_value=True)
        with (
            patch("backend.app.api.routes.inventory.apply_spool_to_slot_via_mqtt", apply),
            patch(
                "backend.app.services.slicer_filament_resolver.resolve_slicer_filament",
                AsyncMock(return_value=("", "", None, None)),
            ),
            patch("backend.app.services.printer_manager.printer_manager"),
        ):
            sent = await tag_preset.apply_internal_spool_preset(
                db_session, printer_id=1, ams_id=0, tray_id=0, spool=spool, current_tray=_tray(), new_load=True
            )
        assert sent is False
        apply.assert_not_awaited()

    async def test_no_preset_of_its_own_never_puts_a_generic_over_the_tag(self, db_session: AsyncSession):
        """Without a preset the resolver may still offer a generic for the material:
        that must not replace the tag's real profile."""
        spool = await _spool(db_session, preset=None)
        apply = AsyncMock(return_value=True)
        with (
            patch("backend.app.api.routes.inventory.apply_spool_to_slot_via_mqtt", apply),
            patch(
                "backend.app.services.slicer_filament_resolver.resolve_slicer_filament",
                AsyncMock(return_value=("GFL99", "GFSL99", None, None)),
            ),
            patch("backend.app.services.printer_manager.printer_manager"),
        ):
            sent = await tag_preset.apply_internal_spool_preset(
                db_session, printer_id=1, ams_id=0, tray_id=0, spool=spool, current_tray=_tray(), new_load=True
            )
        assert sent is False
        apply.assert_not_awaited()

    async def test_nothing_reaching_the_printer_is_tried_again(self, db_session: AsyncSession):
        spool = await _spool(db_session)
        apply = AsyncMock(return_value=False)
        with (
            patch("backend.app.api.routes.inventory.apply_spool_to_slot_via_mqtt", apply),
            patch(
                "backend.app.services.slicer_filament_resolver.resolve_slicer_filament",
                AsyncMock(return_value=("SUN20011", PRESET, None, None)),
            ),
            patch("backend.app.services.printer_manager.printer_manager"),
        ):
            for _ in range(2):
                await tag_preset.apply_internal_spool_preset(
                    db_session, printer_id=1, ams_id=0, tray_id=0, spool=spool, current_tray=_tray(), new_load=True
                )
        assert apply.await_count == 2

    async def test_a_spoolman_spool_gets_its_own_preset_once(self, db_session: AsyncSession):
        apply = AsyncMock(return_value=True)
        spoolman_spool = {"id": 42, "filament": {"material": "PLA"}, "extra": {}}
        with (
            patch("backend.app.api.routes.spoolman_inventory.apply_spoolman_spool_to_slot", apply),
            patch(
                "backend.app.api.routes._spoolman_helpers._map_spoolman_spool",
                return_value={"material": "PLA", "slicer_filament": PRESET, "slicer_filament_name": "META"},
            ),
            patch(
                "backend.app.services.slicer_filament_resolver.resolve_slicer_filament",
                AsyncMock(return_value=("SUN20011", PRESET, None, None)),
            ),
            patch("backend.app.services.printer_manager.printer_manager"),
        ):
            for _ in range(2):
                await tag_preset.apply_spoolman_spool_preset(
                    db_session,
                    printer_id=1,
                    ams_id=0,
                    tray_id=0,
                    spoolman_spool=spoolman_spool,
                    current_tray_info_idx=TAG_IDX,
                    new_load=True,
                )
        apply.assert_awaited_once()

    async def test_the_spoolman_tag_sync_asks_for_it(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        from backend.tests.integration.test_spoolman_ams_sync_broadcast import (
            _enable_spoolman,
            _run_ams_change,
            _tray as parsed_tray,
        )

        printer = await printer_factory(name="H2C")
        await _enable_spoolman(db_session)
        hook = AsyncMock(return_value=True)
        with patch("backend.app.services.tag_preset.apply_spoolman_spool_preset", hook):
            await _run_ams_change(
                printer.id,
                [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "042F56FF", "state": 11}]}],
                parsed={(0, 0): parsed_tray(0, 0)},
            )
        hook.assert_awaited_once()
        assert hook.await_args.kwargs["spoolman_spool"] == {"id": 4242}
        assert hook.await_args.kwargs["current_tray_info_idx"] == "GFA01"
        # A spool new to the slot: a load.
        assert hook.await_args.kwargs["new_load"] is True


class TestLinkTag:
    async def test_linking_a_tag_applies_the_spools_own_preset(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        from backend.tests.integration.test_rfid_tag_link_3658 import TAG_UID, TRAY_UUID, _printer_manager

        printer = await printer_factory()
        spool = await _spool(db_session)
        spool.tray_uuid = None
        await db_session.commit()

        with (
            patch("backend.app.services.printer_manager.printer_manager") as pm,
            patch("backend.app.services.spool_tag_matcher.spool_swaps.record_assignment", new_callable=AsyncMock),
            patch("backend.app.services.spool_relocation.release_other_slots", new_callable=AsyncMock),
            patch("backend.app.api.routes.inventory.ws_manager") as ws,
            patch("backend.app.api.routes.cloud.build_authenticated_cloud", new=_fake_cloud("SUN20011")),
        ):
            _printer_manager(pm)
            ws.broadcast = AsyncMock()
            response = await async_client.patch(
                f"/api/v1/inventory/spools/{spool.id}/link-tag",
                json={
                    "tag_uid": TAG_UID,
                    "tray_uuid": TRAY_UUID,
                    "printer_id": printer.id,
                    "ams_id": 0,
                    "tray_id": 0,
                },
            )

        assert response.status_code == 200, response.text
        assert _sent_idx(pm.get_client.return_value) == ["SUN20011"]
