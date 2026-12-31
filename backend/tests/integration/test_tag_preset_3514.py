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


class TestTagReadAgain:
    """#3514 follow-up (pleasantone): a Re-read RFID after a load sent nothing.
    The printer's answer to the preset never reached the check (on_ams_change
    did not key on the filament id), so the re-read's tag id was taken for it."""

    async def _loaded(self, db_session: AsyncSession, printer_factory, *, preset: str | None = PRESET):
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session, preset=preset)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray(loaded=False))
        load = await _ams_change(printer.id, _tray())  # the tag's profile: a load
        return printer, spool, load

    async def test_a_reread_after_a_load_sends_the_preset_again(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        printer, _spool_row, load = await self._loaded(db_session, printer_factory)
        assert _sent_idx(load) == ["SUN20011"]
        answer = await _ams_change(printer.id, _tray("SUN20011"))

        reread = await _ams_change(printer.id, _tray())

        assert _sent_idx(answer) == [] and _sent_idx(reread) == ["SUN20011"]

    async def test_a_filament_picked_for_the_slot_is_left_alone(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """Only the tag's own id back is a tag read: a filament picked in the
        slicer or on the printer stays, and a later re-read still counts."""
        printer, _spool_row, _load = await self._loaded(db_session, printer_factory)
        await _ams_change(printer.id, _tray("SUN20011"))

        picked = await _ams_change(printer.id, _tray("GFL99"))
        reread = await _ams_change(printer.id, _tray())

        assert _sent_idx(picked) == [] and _sent_idx(reread) == ["SUN20011"]

    async def _reread_button(
        self, db_session: AsyncSession, printer_id: int, idx: str = TAG_IDX, *, filament_id: str = "SUN20011"
    ) -> MagicMock:
        from backend.app.api.routes.printers import _apply_tag_preset_after_refresh
        from backend.tests.integration.test_printers_api import _patch_async_session_to

        tray = _tray(idx)
        client = MagicMock()
        client.ams_set_filament_setting.return_value = True
        client.extrusion_cali_sel.return_value = True
        status = _status([{"id": 0, "tray": [tray]}])
        with (
            patch("backend.app.api.routes.printers.printer_manager") as pm_route,
            patch("backend.app.services.printer_manager.printer_manager") as pm_inv,
            patch("backend.app.core.websocket.ws_manager") as core_ws,
            patch("backend.app.api.routes.cloud.build_authenticated_cloud", new=_fake_cloud(filament_id)),
            _patch_async_session_to(db_session),
        ):
            for pm in (pm_route, pm_inv):
                pm.get_status.return_value = status
                pm.get_client.return_value = client
                pm.get_model.return_value = "H2C"
            core_ws.broadcast = AsyncMock()
            await _apply_tag_preset_after_refresh(printer_id, 0, 0, None)
        return client

    async def test_the_reread_button_applies_a_preset_given_since_the_load(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """The slot stayed on the tag's profile: its id does not change on the
        re-read, so only Bambuddy's own Re-read RFID can tell."""
        printer, spool, load = await self._loaded(db_session, printer_factory, preset=None)
        assert _sent_idx(load) == []
        spool.slicer_filament = PRESET
        await db_session.commit()
        assert _sent_idx(await _ams_change(printer.id, _tray())) == []  # same report: nothing

        client = await self._reread_button(db_session, printer.id)

        assert _sent_idx(client) == ["SUN20011"]

    async def test_the_reread_button_waits_for_the_tags_profile(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """Still on the preset sent at the load when it looks: the report that
        brings the tag's profile back decides, once."""
        printer, _spool_row, _load = await self._loaded(db_session, printer_factory)
        await _ams_change(printer.id, _tray("SUN20011"))

        early = await self._reread_button(db_session, printer.id, "SUN20011")
        reread = await _ams_change(printer.id, _tray())

        assert _sent_idx(early) == [] and _sent_idx(reread) == ["SUN20011"]

    async def test_after_a_restart_the_reread_button_leaves_a_sent_preset_alone(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """The tag's id is not known yet, and the slot shows no Bambu filament id:
        it is not the tag's profile."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("SUN20011"))  # first report after a restart

        client = await self._reread_button(db_session, printer.id, "SUN20011")

        assert _sent_idx(client) == []

    async def test_after_a_restart_a_custom_filament_picked_for_the_slot_stays(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """No load seen, so the tag's id is not known: a tag only sets one of
        Bambu's own ids, a custom filament picked in the slicer is not one. The
        tag's profile coming back later (a printer power cycle) still counts."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("SUN20011"))  # first report after a restart

        picked = await _ams_change(printer.id, _tray("P4d64437"))
        power_cycle = await _ams_change(printer.id, _tray())

        assert _sent_idx(picked) == [] and _sent_idx(power_cycle) == ["SUN20011"]

    async def test_a_report_before_the_printer_applied_the_send_sends_nothing(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """Any push (remain, another slot) can come between the send and the
        answer and still show the tag's id: that is no tag read again."""
        printer, _spool_row, load = await self._loaded(db_session, printer_factory)
        assert _sent_idx(load) == ["SUN20011"]

        before = await _ams_change(printer.id, _tray())
        answer = await _ams_change(printer.id, _tray("SUN20011"))
        reread = await _ams_change(printer.id, _tray())

        assert _sent_idx(before) == [] and _sent_idx(answer) == []
        assert _sent_idx(reread) == ["SUN20011"]

    async def test_after_a_restart_the_reread_button_on_a_sent_generic_copy_still_waits_for_the_tag(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """A tuned copy of Generic PLA reports GFL99, a Bambu id. Looked at while
        the re-read is still running, it is sent again; the tag's profile coming
        back after that is no answer to it, and is decided."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("GFL99"), filament_id="GFL99")  # after a restart

        early = await self._reread_button(db_session, printer.id, "GFL99", filament_id="GFL99")
        tag = await _ams_change(printer.id, _tray(), filament_id="GFL99")

        assert _sent_idx(early) == ["GFL99"] and _sent_idx(tag) == ["GFL99"]

    async def test_a_reload_after_a_restart_learns_the_tags_id(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """Once the spool is loaded again, the tag's id is known: a Bambu filament
        picked for the slot afterwards is no tag read, and stays."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)
        await _ams_change(printer.id, _tray("SUN20011"))  # first report after a restart
        await _ams_change(printer.id, _tray(loaded=False))
        assert _sent_idx(await _ams_change(printer.id, _tray())) == ["SUN20011"]
        await _ams_change(printer.id, _tray("SUN20011"))  # the answer

        picked = await _ams_change(printer.id, _tray("GFL99"))

        assert _sent_idx(picked) == []

    async def test_the_reread_button_on_a_slot_not_seen_yet(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """No AMS report weighed for the slot since Bambuddy started: a Bambu id
        after the re-read is the tag's profile."""
        printer = await printer_factory(name="H2C")
        spool = await _spool(db_session)
        await _kept(db_session, printer.id, spool.id)

        client = await self._reread_button(db_session, printer.id)

        assert _sent_idx(client) == ["SUN20011"]

    async def test_the_reread_route_runs_the_check_after_the_k_profile(self):
        from backend.app.api.routes import printers

        calls: list[str] = []
        with (
            patch.object(printers, "_apply_pa_after_refresh", AsyncMock(side_effect=lambda *a: calls.append("pa"))),
            patch.object(
                printers, "_apply_tag_preset_after_refresh", AsyncMock(side_effect=lambda *a: calls.append("preset"))
            ) as preset,
        ):
            await printers._after_refresh(1, 0, 2, 7)

        assert calls == ["pa", "preset"]
        preset.assert_awaited_once_with(1, 0, 2, 7)

    async def test_the_reread_button_asks_for_a_spoolman_spool_too(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        from backend.app.api.routes.printers import _apply_tag_preset_after_refresh
        from backend.app.models.spoolman_slot_assignment import SpoolmanSlotAssignment
        from backend.tests.integration.test_printers_api import _patch_async_session_to
        from backend.tests.integration.test_spoolman_ams_sync_broadcast import _enable_spoolman

        printer = await printer_factory(name="H2C")
        await _enable_spoolman(db_session)
        db_session.add(SpoolmanSlotAssignment(printer_id=printer.id, ams_id=0, tray_id=0, spoolman_spool_id=42))
        await db_session.commit()
        spoolman = MagicMock()
        spoolman.get_spool = AsyncMock(return_value={"id": 42})
        hook = AsyncMock(return_value=True)
        with (
            patch("backend.app.api.routes.printers.printer_manager") as pm,
            patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=spoolman)),
            patch("backend.app.services.tag_preset.apply_spoolman_spool_preset", hook),
            _patch_async_session_to(db_session),
        ):
            pm.get_status.return_value = _status([{"id": 0, "tray": [_tray()]}])
            await _apply_tag_preset_after_refresh(printer.id, 0, 0, None)

        hook.assert_awaited_once()
        kwargs = hook.await_args.kwargs
        assert kwargs["spoolman_spool"] == {"id": 42}
        assert (kwargs["current_tray_info_idx"], kwargs["tag_read"], kwargs["new_load"]) == (TAG_IDX, True, False)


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

    async def test_the_slots_row_holds_the_id_of_the_preset_sent(
        self, async_client: AsyncClient, db_session: AsyncSession, printer_factory
    ):
        """#4186: the auto-assign records the tag's filament id. The preset sent
        after it has another one, and with the tag's id the slot card would drop
        its name as soon as the printer reports the new id."""
        from sqlalchemy import select

        from backend.app.models.slot_preset import SlotPresetMapping

        printer = await printer_factory(name="H2C")
        await _spool(db_session)

        await _ams_change(printer.id, _tray())

        row = (
            await db_session.execute(
                select(SlotPresetMapping)
                .where(SlotPresetMapping.printer_id == printer.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert (row.preset_id, row.tray_info_idx) == (PRESET, "SUN20011")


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

    async def test_a_spoolman_spools_preset_carries_its_weight(self, db_session: AsyncSession):
        """Sent as an assign sends it, with Spoolman's record of the spool: without
        it the slot was set with no weight and counted as having had it (#3585)."""
        apply = AsyncMock(return_value=True)
        spoolman_spool = {"id": 42, "filament": {"material": "PLA"}, "remaining_weight": 640.0, "extra": {}}
        client = MagicMock()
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
            patch("backend.app.services.spoolman.get_spoolman_client", AsyncMock(return_value=client)),
        ):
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
        assert apply.await_args.kwargs["spool"] is spoolman_spool
        assert apply.await_args.kwargs["client"] is client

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
