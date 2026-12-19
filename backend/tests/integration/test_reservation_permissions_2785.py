"""Printer reservations have permissions of their own (#2785).

reservations:read_own/_all, :create, :update_own/_all and :delete_own/_all,
split like the queue's, with the creator as the owner.
"""

import pytest
from httpx import AsyncClient

BASE = "/api/v1/printer-reservations"


def _body(printer_id: int, **kw):
    body = {"label": "Project X", "printer_ids": [printer_id], "days_mask": 0b11111, "all_day": True}
    body.update(kw)
    return body


async def _login(client: AsyncClient, username: str, password: str) -> dict:
    resp = await client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _user(client: AsyncClient, admin: dict, username: str, group_id: int) -> dict:
    resp = await client.post(
        "/api/v1/users/",
        headers=admin,
        json={"username": username, "password": "Userpass1!", "group_ids": [group_id]},
    )
    assert resp.status_code in (200, 201), resp.text
    return await _login(client, username, "Userpass1!")


@pytest.fixture
async def users(async_client: AsyncClient, printer_factory):
    await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "resadmin", "admin_password": "AdminPass1!"},
    )
    admin = await _login(async_client, "resadmin", "AdminPass1!")
    groups = {g["name"]: g for g in (await async_client.get("/api/v1/groups/", headers=admin)).json()}
    own_reader = await async_client.post(
        "/api/v1/groups/",
        headers=admin,
        json={
            "name": "Own reservations only",
            "permissions": ["reservations:read_own", "reservations:create", "printers:read"],
        },
    )
    assert own_reader.status_code in (200, 201), own_reader.text
    printer = await printer_factory()
    return {
        "admin": admin,
        "op1": await _user(async_client, admin, "resop1", groups["Operators"]["id"]),
        "op2": await _user(async_client, admin, "resop2", groups["Operators"]["id"]),
        "viewer": await _user(async_client, admin, "resviewer", groups["Viewers"]["id"]),
        "own_reader": await _user(async_client, admin, "resown", own_reader.json()["id"]),
        "printer_id": printer.id,
    }


@pytest.mark.asyncio
@pytest.mark.integration
async def test_operators_change_only_their_own(async_client: AsyncClient, users):
    pid = users["printer_id"]
    mine = await async_client.post(BASE, headers=users["op1"], json=_body(pid))
    assert mine.status_code == 200, mine.text
    rid = mine.json()["id"]

    # Everyone in Operators and Viewers sees it.
    for who in ("op2", "viewer"):
        listed = await async_client.get(BASE, headers=users[who])
        assert [r["id"] for r in listed.json()] == [rid], who

    # Another operator may not change or delete it; the creator and admins may.
    put = await async_client.put(f"{BASE}/{rid}", headers=users["op2"], json=_body(pid, label="Mine now"))
    assert put.status_code == 403, put.text
    delete = await async_client.delete(f"{BASE}/{rid}", headers=users["op2"])
    assert delete.status_code == 403, delete.text
    put = await async_client.put(f"{BASE}/{rid}", headers=users["op1"], json=_body(pid, label="Renamed"))
    assert put.status_code == 200, put.text
    delete = await async_client.delete(f"{BASE}/{rid}", headers=users["admin"])
    assert delete.status_code == 200, delete.text


@pytest.mark.asyncio
@pytest.mark.integration
async def test_viewers_cannot_create(async_client: AsyncClient, users):
    resp = await async_client.post(BASE, headers=users["viewer"], json=_body(users["printer_id"]))
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
@pytest.mark.integration
async def test_read_own_sees_only_own(async_client: AsyncClient, users):
    pid = users["printer_id"]
    theirs = await async_client.post(BASE, headers=users["op1"], json=_body(pid, days_mask=0b1))
    assert theirs.status_code == 200, theirs.text
    mine = await async_client.post(BASE, headers=users["own_reader"], json=_body(pid, days_mask=0b10))
    assert mine.status_code == 200, mine.text

    listed = await async_client.get(BASE, headers=users["own_reader"])
    assert [r["id"] for r in listed.json()] == [mine.json()["id"]]
    occurrences = await async_client.get(f"{BASE}/occurrences", headers=users["own_reader"])
    assert {o["reservation_id"] for o in occurrences.json()} == {mine.json()["id"]}
