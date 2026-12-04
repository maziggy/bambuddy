"""The K-profile routes carry a profile's rack nozzle both ways.

A printer with a hotend rack files each profile under one hotend
(``nozzle_pos`` / ``nozzle_sn``). The list has to say which, and an edit or a
delete has to name it, or the profile comes back filed under no nozzle.
Printers that send neither field get the commands they got before.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient

from backend.app.services.bambu_mqtt import KProfile

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

N3 = {
    "slot_id": 0,
    "extruder_id": 0,
    "nozzle_id": "HS00-0.4",
    "nozzle_diameter": "0.4",
    "filament_id": "Pb452a8e",
    "name": "Polymaker PETG 0.4 N3",
    "k_value": "0.015000",
    "nozzle_pos": 18,
    "nozzle_sn": "SN-HOTEND-000003",
}


def _stored(**overrides) -> KProfile:
    fields = {key: value for key, value in N3.items() if key != "slot_id"}
    fields["slot_id"] = 1
    fields.update(overrides)
    return KProfile(**fields)


def _client(table=None):
    client = MagicMock()
    client.state = SimpleNamespace(connected=True)
    client._is_dual_nozzle = False
    client.set_kprofile.return_value = "11"
    client.delete_kprofile.return_value = "10"
    client.set_kprofiles_batch.return_value = "12"
    client.await_cali_ack = AsyncMock(return_value=(True, ""))
    client.get_kprofiles = AsyncMock(return_value=table or [])
    return client


async def _call(async_client: AsyncClient, printer_factory, client, method="post", path="", body=None):
    printer = await printer_factory(model="H3C")
    with (
        patch("backend.app.api.routes.kprofiles.printer_manager") as pm,
        patch("backend.app.api.routes.kprofiles.asyncio.sleep", AsyncMock()),
    ):
        pm.get_client.return_value = client
        url = f"/api/v1/printers/{printer.id}/kprofiles/{path}"
        if method == "get":
            return await async_client.get(url)
        return await async_client.request(method.upper(), url, json=body)


async def test_the_list_says_which_nozzle_each_profile_is_for(async_client, printer_factory):
    table = [_stored(slot_id=0, name="Polymaker PETG 0.4 N1", nozzle_pos=16, nozzle_sn="SN-HOTEND-000001"), _stored()]

    response = await _call(async_client, printer_factory, _client(table), method="get")

    assert response.status_code == 200
    assert [(p["name"], p["nozzle_pos"], p["nozzle_sn"]) for p in response.json()["profiles"]] == [
        ("Polymaker PETG 0.4 N1", 16, "SN-HOTEND-000001"),
        ("Polymaker PETG 0.4 N3", 18, "SN-HOTEND-000003"),
    ]


async def test_a_profile_of_no_nozzle_lists_nulls(async_client, printer_factory):
    table = [_stored(nozzle_pos=None, nozzle_sn=None)]

    response = await _call(async_client, printer_factory, _client(table), method="get")

    (profile,) = response.json()["profiles"]
    assert profile["nozzle_pos"] is None
    assert profile["nozzle_sn"] is None


async def test_a_new_profile_is_sent_with_its_nozzle(async_client, printer_factory):
    client = _client()

    response = await _call(async_client, printer_factory, client, body=N3)

    assert response.status_code == 200
    sent = client.set_kprofile.call_args.kwargs
    assert (sent["nozzle_pos"], sent["nozzle_sn"]) == (18, "SN-HOTEND-000003")


async def test_a_profile_without_a_nozzle_is_sent_without_one(async_client, printer_factory):
    client = _client()
    body = {key: value for key, value in N3.items() if key not in ("nozzle_pos", "nozzle_sn")}

    response = await _call(async_client, printer_factory, client, body=body)

    assert response.status_code == 200
    sent = client.set_kprofile.call_args.kwargs
    assert sent["nozzle_pos"] is None
    assert sent["nozzle_sn"] is None


async def test_an_edit_deletes_and_adds_under_the_same_nozzle(async_client, printer_factory):
    edit = {**N3, "slot_id": 1, "k_value": "0.017000"}
    client = _client(table=[_stored(slot_id=2, k_value="0.017000")])

    response = await _call(async_client, printer_factory, client, body=edit)

    assert response.status_code == 200
    for call in (client.delete_kprofile.call_args, client.set_kprofile.call_args):
        assert (call.kwargs["nozzle_pos"], call.kwargs["nozzle_sn"]) == (18, "SN-HOTEND-000003")


async def test_an_edit_that_landed_on_another_nozzle_is_not_confirmed(async_client, printer_factory):
    """Same name, filament and K on hotend 1 is not the edited hotend-3 profile."""
    edit = {**N3, "slot_id": 1, "k_value": "0.017000"}
    client = _client(table=[_stored(slot_id=0, k_value="0.017000", nozzle_pos=16, nozzle_sn="SN-HOTEND-000001")])

    response = await _call(async_client, printer_factory, client, body=edit)

    assert response.status_code == 502


async def test_an_edit_sent_with_minus_one_is_read_back_as_no_nozzle(async_client, printer_factory):
    """-1 is Studio's "no nozzle"; the profile comes back with none."""
    edit = {**N3, "slot_id": 1, "k_value": "0.017000", "nozzle_pos": -1, "nozzle_sn": ""}
    client = _client(table=[_stored(slot_id=2, k_value="0.017000", nozzle_pos=None, nozzle_sn=None)])

    response = await _call(async_client, printer_factory, client, body=edit)

    assert response.status_code == 200


async def test_a_delete_names_the_nozzle(async_client, printer_factory):
    client = _client()
    body = {**{key: N3[key] for key in ("extruder_id", "nozzle_id", "nozzle_diameter", "filament_id")}, "slot_id": 1}
    body.update(nozzle_pos=18, nozzle_sn="SN-HOTEND-000003", setting_id=None)

    response = await _call(async_client, printer_factory, client, method="delete", body=body)

    assert response.status_code == 200
    sent = client.delete_kprofile.call_args.kwargs
    assert (sent["nozzle_pos"], sent["nozzle_sn"]) == (18, "SN-HOTEND-000003")


async def test_a_batch_names_each_profiles_nozzle(async_client, printer_factory):
    client = _client()
    plain = {key: value for key, value in N3.items() if key not in ("nozzle_pos", "nozzle_sn")}

    response = await _call(async_client, printer_factory, client, path="batch", body=[N3, plain])

    assert response.status_code == 200
    first, second = client.set_kprofiles_batch.call_args.args[0]
    assert (first["nozzle_pos"], first["nozzle_sn"]) == (18, "SN-HOTEND-000003")
    assert second["nozzle_pos"] is None


def _h3c_state(tray_id: int):
    """An H3C with 0.4 standard hotends in rack positions 1 and 3, and a tagged spool in ``tray_id``."""
    state = MagicMock()
    state.nozzles = [MagicMock(nozzle_diameter="0.4", nozzle_type="HS01")]
    state.ams_extruder_map = {}
    state.ams_switch_inlet = None
    state.nozzle_rack = [
        {"id": 16, "diameter": "0.4", "type": "HS01", "serial_number": "SN-HOTEND-000001"},
        {"id": 18, "diameter": "0.4", "type": "HS01", "serial_number": "SN-HOTEND-000003"},
    ]
    state.raw_data = {
        "ams": [
            {
                "id": 32,
                "info": "2006",
                "tray": [
                    {
                        "id": tray_id,
                        "tray_type": "PETG",
                        "tag_uid": "AABBCC1122334400",
                        "tray_uuid": "11223344556677880011223344556677",
                        "tray_info_idx": "GFG99",
                        "cali_idx": -1,
                    }
                ],
            }
        ],
        "vt_tray": [],
    }
    return state


async def _reapply(db_session, printer_factory, tray_id: int, rows):
    """The K profile re-selected for the spool in AMS 3H ``tray_id``, given its stored ``rows``."""
    from backend.app.api.routes.printers import _apply_pa_after_refresh
    from backend.app.models.spool import Spool
    from backend.app.models.spool_assignment import SpoolAssignment
    from backend.app.models.spool_k_profile import SpoolKProfile

    printer = await printer_factory(model="H3C")
    spool = Spool(material="PETG", color_name="Black", rgba="000000FF")
    db_session.add(spool)
    await db_session.flush()
    db_session.add(SpoolAssignment(spool_id=spool.id, printer_id=printer.id, ams_id=32, tray_id=tray_id))
    for nozzle_pos, cali_idx in rows:
        db_session.add(
            SpoolKProfile(
                spool_id=spool.id,
                printer_id=printer.id,
                extruder=0,
                nozzle_diameter="0.4",
                k_value=0.015,
                cali_idx=cali_idx,
                nozzle_pos=nozzle_pos,
            )
        )
    await db_session.commit()

    client = MagicMock()
    client.extrusion_cali_sel = MagicMock(return_value=True)
    session = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=db_session)
    session.__aexit__ = AsyncMock(return_value=None)
    with (
        patch("backend.app.api.routes.printers.asyncio.sleep", AsyncMock()),
        patch("backend.app.api.routes.printers.printer_manager") as pm,
        patch("backend.app.core.database.async_session", return_value=session),
    ):
        pm.get_client.return_value = client
        pm.get_status.return_value = _h3c_state(tray_id)
        pm.get_model.return_value = "H3C"
        await _apply_pa_after_refresh(printer.id, ams_id=32, slot_id=tray_id)
    return client.extrusion_cali_sel


async def test_a_spool_in_slot_three_gets_nozzle_threes_stored_profile(db_session, printer_factory):
    """Two 0.4 standard hotends, one stored row each: the slot's own hotend decides."""
    sel = await _reapply(db_session, printer_factory, tray_id=2, rows=[(16, 3), (18, 1)])

    sel.assert_called_once()
    assert sel.call_args.kwargs["cali_idx"] == 1


async def test_a_spool_moved_to_another_hotend_does_not_take_the_old_profile_along(db_session, printer_factory):
    """Stored for nozzle 1 only; in slot 3 the stored row is not nozzle 3's."""
    sel = await _reapply(db_session, printer_factory, tray_id=2, rows=[(16, 3)])

    assert all(call.kwargs.get("cali_idx") != 3 for call in sel.call_args_list)


async def test_a_row_stored_without_a_nozzle_still_applies(db_session, printer_factory):
    sel = await _reapply(db_session, printer_factory, tray_id=2, rows=[(None, 7)])

    sel.assert_called_once()
    assert sel.call_args.kwargs["cali_idx"] == 7


async def test_configuring_a_slot_files_the_spools_row_under_that_slots_nozzle_and_flow(
    async_client, db_session, printer_factory
):
    """A row first saved for a Standard nozzle, re-chosen on the TPU hotend's slot, says so."""
    from sqlalchemy import select

    from backend.app.models.spool import Spool
    from backend.app.models.spool_assignment import SpoolAssignment
    from backend.app.models.spool_k_profile import SpoolKProfile

    printer = await printer_factory(model="H3C")
    spool = Spool(material="TPU", color_name="Black", rgba="000000FF")
    db_session.add(spool)
    await db_session.flush()
    db_session.add(SpoolAssignment(spool_id=spool.id, printer_id=printer.id, ams_id=32, tray_id=7))
    db_session.add(
        SpoolKProfile(
            spool_id=spool.id,
            printer_id=printer.id,
            extruder=0,
            nozzle_diameter="0.4",
            nozzle_type="HS",
            nozzle_pos=16,
            k_value=0.02,
            cali_idx=3,
        )
    )
    await db_session.commit()
    spool_id, printer_id = spool.id, printer.id

    state = _h3c_state(7)
    state.nozzle_rack.append({"id": 23, "diameter": "0.4", "type": "HT01", "serial_number": "SN-HOTEND-000008"})
    client = MagicMock()
    with patch("backend.app.api.routes.printers.printer_manager") as pm:
        pm.get_client.return_value = client
        pm.get_status.return_value = state
        pm.get_model.return_value = "H3C"
        response = await async_client.post(
            f"/api/v1/printers/{printer_id}/slots/32/7/configure",
            params={
                "tray_info_idx": "GFU99",
                "tray_type": "TPU",
                "tray_sub_brands": "Generic TPU",
                "tray_color": "000000FF",
                "nozzle_temp_min": 200,
                "nozzle_temp_max": 250,
                "cali_idx": 9,
                "nozzle_diameter": "0.4",
                "k_value": 0.03,
            },
        )

    assert response.status_code == 200
    db_session.expire_all()
    (row,) = (await db_session.execute(select(SpoolKProfile).where(SpoolKProfile.spool_id == spool_id))).scalars().all()
    assert (row.cali_idx, row.nozzle_pos, row.nozzle_type) == (9, 23, "HT")


async def test_no_k_profile_on_a_rack_slot_keeps_another_hotends_row(async_client, db_session, printer_factory):
    """Configure Slot's "No K profile" (#3857) on slot 1 clears hotend 1's row, not hotend 3's."""
    from sqlalchemy import select

    from backend.app.models.spool import Spool
    from backend.app.models.spool_assignment import SpoolAssignment
    from backend.app.models.spool_k_profile import SpoolKProfile

    printer = await printer_factory(model="H3C")
    spool = Spool(material="PETG", color_name="Black", rgba="000000FF")
    db_session.add(spool)
    await db_session.flush()
    db_session.add(SpoolAssignment(spool_id=spool.id, printer_id=printer.id, ams_id=32, tray_id=0))
    for nozzle_pos, cali_idx in ((16, 3), (18, 1)):
        db_session.add(
            SpoolKProfile(
                spool_id=spool.id,
                printer_id=printer.id,
                extruder=0,
                nozzle_diameter="0.4",
                nozzle_type="HS",
                nozzle_pos=nozzle_pos,
                k_value=0.02,
                cali_idx=cali_idx,
            )
        )
    await db_session.commit()
    spool_id, printer_id = spool.id, printer.id

    with patch("backend.app.api.routes.printers.printer_manager") as pm:
        pm.get_client.return_value = MagicMock()
        pm.get_status.return_value = _h3c_state(0)
        pm.get_model.return_value = "H3C"
        response = await async_client.post(
            f"/api/v1/printers/{printer_id}/slots/32/0/configure",
            params={
                "tray_info_idx": "GFG99",
                "tray_type": "PETG",
                "tray_sub_brands": "Generic PETG",
                "tray_color": "000000FF",
                "nozzle_temp_min": 220,
                "nozzle_temp_max": 260,
                "cali_idx": -1,
                "clear_k_profile": True,
                "nozzle_diameter": "0.4",
            },
        )

    assert response.status_code == 200
    db_session.expire_all()
    rows = (await db_session.execute(select(SpoolKProfile).where(SpoolKProfile.spool_id == spool_id))).scalars().all()
    assert [(row.nozzle_pos, row.cali_idx) for row in rows] == [(18, 1)]


async def test_configuring_a_slot_without_a_rack_stores_the_row_as_before(async_client, db_session, printer_factory):
    """An H2D slot: no rack nozzle on the row, and the flow it was stored with is left alone."""
    from sqlalchemy import select

    from backend.app.models.spool import Spool
    from backend.app.models.spool_assignment import SpoolAssignment
    from backend.app.models.spool_k_profile import SpoolKProfile

    printer = await printer_factory(model="H2D")
    spool = Spool(material="PLA", color_name="Red", rgba="FF0000FF")
    db_session.add(spool)
    await db_session.flush()
    db_session.add(SpoolAssignment(spool_id=spool.id, printer_id=printer.id, ams_id=0, tray_id=1))
    db_session.add(
        SpoolKProfile(spool_id=spool.id, printer_id=printer.id, extruder=0, nozzle_diameter="0.4", k_value=0.02)
    )
    await db_session.commit()
    spool_id, printer_id = spool.id, printer.id

    state = MagicMock()
    state.nozzles = [
        MagicMock(nozzle_diameter="0.4", nozzle_type="HH01"),
        MagicMock(nozzle_diameter="0.4", nozzle_type="HS01"),
    ]
    state.ams_extruder_map = {"0": 0}
    state.ams_switch_inlet = None
    state.nozzle_rack = []
    state.raw_data = {"ams": [{"id": 0, "tray": [{"id": 1, "tray_type": "PLA", "cali_idx": -1}]}], "vt_tray": []}
    with patch("backend.app.api.routes.printers.printer_manager") as pm:
        pm.get_client.return_value = MagicMock()
        pm.get_status.return_value = state
        pm.get_model.return_value = "H2D"
        response = await async_client.post(
            f"/api/v1/printers/{printer_id}/slots/0/1/configure",
            params={
                "tray_info_idx": "GFL99",
                "tray_type": "PLA",
                "tray_sub_brands": "Generic PLA",
                "tray_color": "FF0000FF",
                "nozzle_temp_min": 190,
                "nozzle_temp_max": 230,
                "cali_idx": 9,
                "nozzle_diameter": "0.4",
                "k_value": 0.03,
            },
        )

    assert response.status_code == 200
    db_session.expire_all()
    (row,) = (await db_session.execute(select(SpoolKProfile).where(SpoolKProfile.spool_id == spool_id))).scalars().all()
    assert (row.cali_idx, row.nozzle_pos, row.nozzle_type) == (9, None, None)
