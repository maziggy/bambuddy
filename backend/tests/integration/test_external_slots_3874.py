"""Name and link per external spool input (#3874).

``GET/PUT /printers/{id}/external-slots[/{tray_id}]``: a display name shown in
place of "External" and an optional http(s) link the slot's popover opens.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.models.external_slot import ExternalSlotSetting
from backend.tests.integration.test_bulk_reads_api import _user as _scoped_user
from backend.tests.integration.test_printer_scope_1727 import _admin_token, _auth, _group, _user

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


def _url(printer_id: int, tray_id: int | None = None) -> str:
    base = f"/api/v1/printers/{printer_id}/external-slots"
    return base if tray_id is None else f"{base}/{tray_id}"


async def test_empty_until_one_is_set(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    response = await async_client.get(_url(printer.id))
    assert response.status_code == 200
    assert response.json() == {}


async def test_save_and_read_back(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    saved = await async_client.put(
        _url(printer.id, 255), json={"name": "  ASR 5th Wheel  ", "link": " http://asr-1.local/app "}
    )
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"name": "ASR 5th Wheel", "link": "http://asr-1.local/app"}

    response = await async_client.get(_url(printer.id))
    assert response.json() == {"255": {"name": "ASR 5th Wheel", "link": "http://asr-1.local/app"}}


async def test_update_keeps_one_row_per_slot(async_client: AsyncClient, printer_factory, db_session):
    printer = await printer_factory()
    await async_client.put(_url(printer.id, 254), json={"name": "Dryer"})
    await async_client.put(_url(printer.id, 254), json={"name": "Dryer box", "link": "https://dryer.example"})

    rows = (
        (await db_session.execute(select(ExternalSlotSetting).where(ExternalSlotSetting.printer_id == printer.id)))
        .scalars()
        .all()
    )
    assert [(r.tray_id, r.name, r.link) for r in rows] == [(254, "Dryer box", "https://dryer.example")]


async def test_name_or_link_alone(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    await async_client.put(_url(printer.id, 254), json={"name": "Left feeder"})
    await async_client.put(_url(printer.id, 255), json={"link": "https://feeder.example/"})
    assert (await async_client.get(_url(printer.id))).json() == {
        "254": {"name": "Left feeder", "link": None},
        "255": {"name": None, "link": "https://feeder.example/"},
    }


async def test_empty_name_and_link_clear_the_slot(async_client: AsyncClient, printer_factory, db_session):
    printer = await printer_factory()
    await async_client.put(_url(printer.id, 255), json={"name": "Feeder", "link": "http://f.local"})
    cleared = await async_client.put(_url(printer.id, 255), json={"name": "   ", "link": ""})
    assert cleared.status_code == 200
    assert (await async_client.get(_url(printer.id))).json() == {}
    rows = await db_session.execute(select(ExternalSlotSetting).where(ExternalSlotSetting.printer_id == printer.id))
    assert rows.scalars().all() == []


async def test_rack_inputs_are_external_slots(async_client: AsyncClient, printer_factory):
    """The H3C/P3C's per-hotend inputs are 247-253 besides 254/255."""
    printer = await printer_factory()
    for tray_id in (247, 250, 253):
        response = await async_client.put(_url(printer.id, tray_id), json={"name": f"Ext {tray_id}"})
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("tray_id", [0, 3, 128, 246, 256])
async def test_only_external_tray_ids(async_client: AsyncClient, printer_factory, tray_id):
    printer = await printer_factory()
    response = await async_client.put(_url(printer.id, tray_id), json={"name": "x"})
    assert response.status_code == 422


async def test_unknown_printer(async_client: AsyncClient):
    response = await async_client.put(_url(999999, 255), json={"name": "x"})
    assert response.status_code == 404


@pytest.mark.parametrize(
    "link",
    [
        "javascript:alert(1)",
        "JAVASCRIPT:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "ftp://feeder.local/",
        "feeder.local/app",
        "//feeder.local/app",
        "http://",
        "http:///app",
        "http://feeder.local/a b",
        "http://feeder.local/\napp",
        "http:/feeder.local",
        "http:feeder.local",
        "http://feeder.local:99999/",
        "http://feeder\x7f.local/",
        "http://feeder\u200b.local/",
        "http://feeder.local/\u202eppa",
        "http://a<b>.local/",
        "http://user@/",
        "http://feeder.local:0/",
        "http://[::1]:0/",
        "http://[fe80::1%25eth0]/",
        "http://256.1.1.1/",
        "http://1.2.3/",
        "http://0x7f.0.0.1/",
        "http://010.1.1.1/",
        "http://a.1/",
        "http://ho%41st/",
        "http://host\\path",
        "http://feeder.local/x\\y",
    ],
)
async def test_only_http_and_https_links(async_client: AsyncClient, printer_factory, link):
    printer = await printer_factory()
    response = await async_client.put(_url(printer.id, 255), json={"name": "Feeder", "link": link})
    assert response.status_code == 422, link
    assert (await async_client.get(_url(printer.id))).json() == {}


@pytest.mark.parametrize(
    "link",
    [
        "http://asr-1.local/app",
        "https://10.0.0.5:8080/",
        "HTTPS://Feeder.Example",
        "http://[::1]:8080/x?y=1#z",
        "http://192.168.1.10:65535/",
        "http://feeder.local/a%20b",
    ],
)
async def test_http_and_https_links_are_kept(async_client: AsyncClient, printer_factory, link):
    printer = await printer_factory()
    response = await async_client.put(_url(printer.id, 255), json={"link": link})
    assert response.status_code == 200, response.text
    assert response.json()["link"] == link


async def test_length_limits(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    assert (await async_client.put(_url(printer.id, 255), json={"name": "n" * 50})).status_code == 200
    assert (await async_client.put(_url(printer.id, 255), json={"name": "n" * 51})).status_code == 422
    link = "http://feeder.local/" + "a" * 480
    assert len(link) == 500
    assert (await async_client.put(_url(printer.id, 255), json={"link": link})).status_code == 200
    assert (await async_client.put(_url(printer.id, 255), json={"link": link + "a"})).status_code == 422


async def test_bulk_read(async_client: AsyncClient, printer_factory):
    first = await printer_factory()
    second = await printer_factory()
    await async_client.put(_url(first.id, 255), json={"name": "Feeder"})
    response = await async_client.get(f"/api/v1/bulk/external-slots?ids={first.id},{second.id}")
    assert response.status_code == 200
    assert response.json() == {str(first.id): {"255": {"name": "Feeder", "link": None}}, str(second.id): {}}


async def test_deleting_the_printer_drops_its_slots(async_client: AsyncClient, printer_factory, db_session):
    """SQLite runs without foreign keys; sqlite_fk applies the cascade."""
    printer = await printer_factory()
    await async_client.put(_url(printer.id, 255), json={"name": "Feeder"})
    response = await async_client.delete(f"/api/v1/printers/{printer.id}")
    assert response.status_code == 200, response.text
    rows = await db_session.execute(select(ExternalSlotSetting).where(ExternalSlotSetting.printer_id == printer.id))
    assert rows.scalars().all() == []


async def test_editing_needs_printer_update(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    admin = await _admin_token(async_client)
    reader_group = await _group(async_client, admin, "readers", permissions=["printers:read"])
    writer_group = await _group(async_client, admin, "writers", permissions=["printers:read", "printers:update"])
    reader = _auth((await _user(async_client, admin, "reader", [reader_group]))[0])
    writer = _auth((await _user(async_client, admin, "writer", [writer_group]))[0])

    refused = await async_client.put(_url(printer.id, 255), headers=reader, json={"name": "Feeder"})
    assert refused.status_code == 403, refused.text
    allowed = await async_client.put(_url(printer.id, 255), headers=writer, json={"name": "Feeder"})
    assert allowed.status_code == 200, allowed.text

    # Reading only needs printers:read.
    read = await async_client.get(_url(printer.id), headers=reader)
    assert read.status_code == 200
    assert read.json() == {"255": {"name": "Feeder", "link": None}}


async def test_a_printer_outside_the_scope_can_be_neither_read_nor_changed(async_client: AsyncClient, printer_factory):
    mine, other = await printer_factory(name="Mine"), await printer_factory(name="Other")
    await async_client.put(_url(other.id, 255), json={"name": "Their feeder"})
    admin = await _admin_token(async_client)
    jwt, _ = await _scoped_user(
        async_client, admin, "scoped", ["printers:read", "printers:update"], printer_ids=[mine.id]
    )
    headers = _auth(jwt)

    assert (await async_client.put(_url(mine.id, 255), headers=headers, json={"name": "Mine"})).status_code == 200
    read = await async_client.get(_url(other.id), headers=headers)
    write = await async_client.put(_url(other.id, 255), headers=headers, json={"name": "Hijacked"})
    assert read.status_code in (403, 404), read.text
    assert write.status_code in (403, 404), write.text
    assert (await async_client.get(_url(other.id), headers=_auth(admin))).json() == {
        "255": {"name": "Their feeder", "link": None}
    }
