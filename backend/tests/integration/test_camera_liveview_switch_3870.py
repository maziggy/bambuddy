"""Switching the live-view camera (#3870): printers:control gates the route."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.api.routes import camera
from backend.app.core import database as _database_module
from backend.app.core.database import seed_default_groups
from backend.app.core.permissions import Permission
from backend.app.models.group import Group
from backend.app.services import camera_switch

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PASSWORD = "UserPass1!"


class FakeClient:
    """A printer that confirms a switch 0.2 s later. With ``callback_printer``
    set, the report also runs the MQTT callback, as the real client does."""

    def __init__(self, cameras, current, *, reports=True, callback_printer: int | None = None):
        self.state = SimpleNamespace(connected=True, liveview_cameras=cameras, liveview_camera=current)
        self.sent: list[int] = []
        self.reports = reports
        self.callback_printer = callback_printer
        self.noted_at: float | None = None
        self.publishes = True

    def _report(self, camera_id: int) -> None:
        self.state.liveview_camera = camera_id
        if self.callback_printer is not None:
            camera_switch.note_switch(self.callback_printer)
            self.noted_at = camera_switch.switched_at(self.callback_printer)

    def set_liveview_camera(self, camera_id: int) -> bool:
        # As the real client: nothing is published while disconnected.
        if not self.state.connected or not self.publishes:
            return False
        self.sent.append(camera_id)
        if self.reports:
            asyncio.get_running_loop().call_later(0.2, self._report, camera_id)
        return True


def _manager(client):
    return patch("backend.app.services.printer_manager.printer_manager.get_client", return_value=client)


def _url(printer_id: int, name: str) -> str:
    return f"/api/v1/printers/{printer_id}/camera/liveview?camera={name}"


async def test_switch_sends_command_and_waits_for_the_report(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    client = FakeClient([5, 4], 4)
    with _manager(client):
        response = await async_client.post(_url(printer.id, "birdseye"))
    assert response.status_code == 200, response.text
    assert response.json() == {"active_camera": "birdseye"}
    assert client.sent == [5]


async def test_a_disconnected_printer_is_refused_before_anything_is_sent(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    client = FakeClient([5, 4], 4)
    client.state.connected = False
    with _manager(client):
        response = await async_client.post(_url(printer.id, "birdseye"))
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == "Printer not connected"
    assert client.sent == []


async def test_a_switch_that_could_not_be_sent_is_an_error(async_client: AsyncClient, printer_factory):
    """Not a 200 for a camera that never changed."""
    printer = await printer_factory()
    client = FakeClient([5, 4], 4)
    client.publishes = False
    with _manager(client):
        response = await async_client.post(_url(printer.id, "birdseye"))
    assert response.status_code == 500, response.text
    assert response.json()["detail"] == "Failed to send the camera switch"
    assert client.state.liveview_camera == 4


async def test_already_live_sends_nothing(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    client = FakeClient([5, 4], 5)
    with _manager(client):
        response = await async_client.post(_url(printer.id, "birdseye"))
    assert response.status_code == 200
    assert client.sent == []


async def test_a_switch_back_waits_for_the_one_under_way(async_client: AsyncClient, printer_factory):
    """Before the first is confirmed the old camera still reads as live: the
    second was answered as done without being sent, and lost."""
    printer = await printer_factory()
    client = FakeClient([5, 4], 4)
    with _manager(client):
        first = asyncio.create_task(async_client.post(_url(printer.id, "birdseye")))
        while not client.sent:
            await asyncio.sleep(0.01)
        second = await async_client.post(_url(printer.id, "chamber"))
        assert (await first).json() == {"active_camera": "birdseye"}
    assert second.json() == {"active_camera": "chamber"}
    assert client.sent == [5, 4]
    assert client.state.liveview_camera == 4


async def test_switch_is_recorded_once_when_the_mqtt_callback_did(async_client: AsyncClient, printer_factory):
    """A second record after the callback's could restart the stream twice."""
    printer = await printer_factory()
    client = FakeClient([5, 4], 4, callback_printer=printer.id)
    with _manager(client):
        response = await async_client.post(_url(printer.id, "birdseye"))
    assert response.status_code == 200, response.text
    assert client.noted_at is not None
    assert camera_switch.switched_at(printer.id) == client.noted_at


async def test_switch_is_recorded_when_the_mqtt_callback_did_not(async_client: AsyncClient, printer_factory):
    """The callback skips a printer's first report (previous camera unknown)."""
    printer = await printer_factory()
    client = FakeClient([5, 4], 4)
    camera_switch.note_switch(printer.id, at=100.0)  # an older switch
    with _manager(client):
        response = await async_client.post(_url(printer.id, "birdseye"))
    assert response.status_code == 200, response.text
    noted = camera_switch.switched_at(printer.id)
    assert noted is not None and noted > 100.0


async def test_unknown_camera_name_is_422(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    client = FakeClient([5, 4], 4)
    with _manager(client):
        assert (await async_client.post(_url(printer.id, "nozzle"))).status_code == 422
    assert client.sent == []


async def test_unoffered_camera_is_400(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    client = FakeClient([4], 4)
    with _manager(client):
        assert (await async_client.post(_url(printer.id, "birdseye"))).status_code == 400
    assert client.sent == []


async def test_not_connected_is_400(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    with _manager(None):
        assert (await async_client.post(_url(printer.id, "birdseye"))).status_code == 400


async def test_unknown_printer_is_404(async_client: AsyncClient):
    assert (await async_client.post(_url(9999, "birdseye"))).status_code == 404


async def test_not_confirmed_is_504(async_client: AsyncClient, printer_factory):
    printer = await printer_factory()
    client = FakeClient([5, 4], 4, reports=False)
    with _manager(client), patch.object(camera, "LIVEVIEW_CONFIRM_TIMEOUT", 0.3):
        response = await async_client.post(_url(printer.id, "birdseye"))
    assert response.status_code == 504
    assert client.sent == [5]


async def test_a_disconnect_while_waiting_is_400_not_504(async_client: AsyncClient, printer_factory):
    """The printer drops off before it confirms: the not-connected answer at
    once, as a retry would get, not "busy, try again" after the timeout (#3870)."""
    printer = await printer_factory()
    client = FakeClient([5, 4], 4, reports=False)

    def send_then_drop(camera_id: int) -> bool:
        client.sent.append(camera_id)
        asyncio.get_running_loop().call_later(0.1, setattr, client.state, "connected", False)
        return True

    client.set_liveview_camera = send_then_drop
    with _manager(client), patch.object(camera, "LIVEVIEW_CONFIRM_TIMEOUT", 5.0):
        started = asyncio.get_running_loop().time()
        response = await async_client.post(_url(printer.id, "birdseye"))
        waited = asyncio.get_running_loop().time() - started
    assert response.status_code == 400
    assert response.json()["detail"] == "Printer not connected"
    assert waited < 2.0


async def test_external_camera_is_409(async_client: AsyncClient, printer_factory):
    printer = await printer_factory(external_camera_enabled=True, external_camera_url="rtsp://x")
    client = FakeClient([5, 4], 4)
    with _manager(client):
        response = await async_client.post(_url(printer.id, "birdseye"))
    assert response.status_code == 409
    assert client.sent == []


def _auth(jwt: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {jwt}"}


async def _login_group_user(client: AsyncClient, admin_jwt: str, name: str, permissions: list[str]) -> str:
    group = await client.post(
        "/api/v1/groups/", headers=_auth(admin_jwt), json={"name": name, "permissions": permissions}
    )
    assert group.status_code == 201, group.text
    created = await client.post(
        "/api/v1/users/",
        headers=_auth(admin_jwt),
        json={"username": name, "password": PASSWORD, "role": "user", "group_ids": [group.json()["id"]]},
    )
    assert created.status_code in (200, 201), created.text
    login = await client.post("/api/v1/auth/login", json={"username": name, "password": PASSWORD})
    return login.json()["access_token"]


async def test_requires_printers_control(async_client: AsyncClient, printer_factory):
    await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "swadmin", "admin_password": "AdminPass1!"},
    )
    admin = await async_client.post("/api/v1/auth/login", json={"username": "swadmin", "password": "AdminPass1!"})
    admin_jwt = admin.json()["access_token"]
    printer = await printer_factory()
    base = ["camera:view", "printers:read"]
    without = await _login_group_user(async_client, admin_jwt, "nosw", base)
    with_ = await _login_group_user(async_client, admin_jwt, "withsw", [*base, "printers:control"])

    client = FakeClient([5, 4], 4)
    with _manager(client):
        denied = await async_client.post(_url(printer.id, "birdseye"), headers=_auth(without))
        assert denied.status_code == 403
        assert client.sent == []
        allowed = await async_client.post(_url(printer.id, "birdseye"), headers=_auth(with_))
        assert allowed.status_code == 200, allowed.text


async def test_an_api_key_that_controls_printers_can_switch(async_client: AsyncClient, printer_factory):
    await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "keyadmin", "admin_password": "AdminPass1!"},
    )
    admin = await async_client.post("/api/v1/auth/login", json={"username": "keyadmin", "password": "AdminPass1!"})
    admin_auth = _auth(admin.json()["access_token"])
    printer = await printer_factory()

    async def _key(**flags) -> dict[str, str]:
        response = await async_client.post("/api/v1/api-keys/", headers=admin_auth, json={"name": "auto", **flags})
        assert response.status_code == 200, response.text
        return {"X-API-Key": response.json()["key"]}

    read_only = await _key(can_queue=False, can_control_printer=False, can_read_status=True)
    control = await _key(can_control_printer=True)

    client = FakeClient([5, 4], 4)
    with _manager(client):
        assert (await async_client.post(_url(printer.id, "birdseye"), headers=read_only)).status_code == 403
        assert client.sent == []
        allowed = await async_client.post(_url(printer.id, "birdseye"), headers=control)
        assert allowed.status_code == 200, allowed.text
    assert client.sent == [5]


async def test_the_live_view_broadcaster_is_told_its_printer(async_client: AsyncClient, printer_factory):
    """It needs the printer to drop the old camera's frame for a late joiner
    after a switch (see test_camera_switch_3870)."""
    from unittest.mock import MagicMock

    printer = await printer_factory()
    asked: dict = {}
    broadcaster = MagicMock(subscriber_count=1)

    async def _subscribe():
        return MagicMock()

    broadcaster.subscribe = _subscribe

    async def _get_broadcaster(_key, _factory, **kwargs):
        asked.update(kwargs)
        return broadcaster

    async def _iter_subscriber(*_args, **_kwargs):
        yield b"--frame\r\n"

    with (
        patch("backend.app.api.routes.camera.get_or_create_broadcaster", _get_broadcaster),
        patch("backend.app.api.routes.camera.iter_subscriber", _iter_subscriber),
    ):
        response = await async_client.get(f"/api/v1/printers/{printer.id}/camera/stream")

    assert response.status_code == 200, response.text
    assert asked.get("printer_id") == printer.id
