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
