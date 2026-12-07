"""camera:view_own: watching the camera only during one's own print (#3854).

A print is the caller's when the run open on the printer came from a queue job
they created. Without camera:view, the stream, the snapshot, the camera status,
its stop and the camera button's access check pass only then. A stream opened
that way ends when a print starts or ends on the printer, and the 30 s
re-check also compares the run it was opened for. camera:view is unchanged.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.responses import Response
from httpx import AsyncClient
from sqlalchemy import text

from backend.app.api.routes import camera
from backend.app.core import auth
from backend.app.models.archive import PrintArchive
from backend.app.models.print_log import RUN_OPEN, PrintLogEntry
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.printer import Printer
from backend.app.services import camera_own_view
from backend.app.utils.local_time import utcnow_naive

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

PASSWORD = "UserPass1!"


def _auth(jwt: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {jwt}"}


@pytest.fixture
async def admin_jwt(async_client: AsyncClient) -> str:
    await async_client.post(
        "/api/v1/auth/setup",
        json={"auth_enabled": True, "admin_username": "ownadmin", "admin_password": "AdminPass1!"},
    )
    login = await async_client.post("/api/v1/auth/login", json={"username": "ownadmin", "password": "AdminPass1!"})
    return login.json()["access_token"]


async def _printer(db_session, serial: str) -> int:
    row = Printer(
        name=serial,
        serial_number=serial,
        ip_address="192.0.2.71",
        access_code="x",
        external_camera_enabled=True,
        external_camera_url="http://192.0.2.72/mjpeg",
        external_camera_type="mjpeg",
    )
    db_session.add(row)
    await db_session.commit()
    return row.id


@pytest.fixture
async def printer(db_session) -> int:
    return await _printer(db_session, "OWN-CAM-1")


async def _group(client: AsyncClient, admin_jwt: str, name: str, permissions: list[str], **extra) -> int:
    response = await client.post(
        "/api/v1/groups/", headers=_auth(admin_jwt), json={"name": name, "permissions": permissions, **extra}
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def _user(client: AsyncClient, admin_jwt: str, username: str, group_ids: list[int]) -> tuple[int, str]:
    created = await client.post(
        "/api/v1/users/",
        headers=_auth(admin_jwt),
        json={"username": username, "password": PASSWORD, "role": "user", "group_ids": group_ids},
    )
    assert created.status_code in (200, 201), created.text
    login = await client.post("/api/v1/auth/login", json={"username": username, "password": PASSWORD})
    return created.json()["id"], login.json()["access_token"]


@pytest.fixture
async def friends(async_client: AsyncClient, admin_jwt: str) -> int:
    return await _group(async_client, admin_jwt, "Friends", ["camera:view_own", "printers:read"])


@pytest.fixture
async def friend(async_client: AsyncClient, admin_jwt: str, friends: int) -> tuple[int, str]:
    """A user with camera:view_own and no camera:view: (user id, JWT)."""
    return await _user(async_client, admin_jwt, "friend", [friends])


@pytest.fixture
async def other(async_client: AsyncClient, admin_jwt: str, friends: int) -> tuple[int, str]:
    """Another user of the same group."""
    return await _user(async_client, admin_jwt, "otherfriend", [friends])


@pytest.fixture
async def watcher(async_client: AsyncClient, admin_jwt: str) -> tuple[int, str]:
    """A user with camera:view."""
    group = await _group(async_client, admin_jwt, "Watchers", ["camera:view", "printers:read"])
    return await _user(async_client, admin_jwt, "watcher", [group])


async def _start(db_session, printer_id: int, owner: int | None, *, queued: bool = True) -> int:
    """A print running on the printer: its open run, from a queue job of
    ``owner`` unless not ``queued``. Returns the run id."""
    item_id = None
    if queued:
        item = PrintQueueItem(printer_id=printer_id, status="printing", created_by_id=owner)
        db_session.add(item)
        await db_session.flush()
        item_id = item.id
    run = PrintLogEntry(
        status=RUN_OPEN,
        printer_id=printer_id,
        queue_item_id=item_id,
        print_name="part",
        started_at=utcnow_naive(),
        # The archive's uploader, copied onto the run: not who queued this print.
        created_by_id=owner,
    )
    db_session.add(run)
    await db_session.commit()
    return run.id


async def _end(db_session, run_id: int) -> None:
    await db_session.execute(
        text("UPDATE print_log_entries SET status = 'completed', completed_at = :t WHERE id = :id"),
        {"t": utcnow_naive(), "id": run_id},
    )
    await db_session.commit()


@pytest.fixture(autouse=True)
def _settled():
    """No print start or end left over from another test's printer 1."""
    camera_own_view._handling.clear()
    camera_own_view._awaiting_run.clear()
    yield
    camera_own_view._handling.clear()
    camera_own_view._awaiting_run.clear()


@pytest.fixture(autouse=True)
def _frames(monkeypatch):
    """An endless camera, and a re-check before every frame."""

    async def frames(*_args, on_frame=None, **_kwargs):
        while True:
            on_frame(b"\xff\xd8f\xff\xd9")
            yield b"--frame\r\n"
            await asyncio.sleep(0)

    monkeypatch.setattr(camera, "STREAM_RECHECK_SECONDS", 0.0)
    monkeypatch.setattr(camera, "STREAM_RECHECK_RETRY_SECONDS", 0.0)
    with patch("backend.app.services.external_camera.generate_mjpeg_stream", frames):
        yield


async def _mint(client: AsyncClient, jwt: str) -> str:
    response = await client.post("/api/v1/printers/camera/stream-token", headers=_auth(jwt))
    assert response.status_code == 200, response.text
    return response.json()["token"]


async def _stream_opener(printer_id: int, token: str):
    """The stream's (and the snapshot's) token check, as the route runs it."""
    return await auth.require_camera_stream_token_if_auth_enabled(own_prints=True)(printer_id, token, None, None)


async def _refused(printer_id: int, token: str) -> bool:
    try:
        await _stream_opener(printer_id, token)
    except HTTPException:
        return True
    return False


def _request() -> MagicMock:
    request = MagicMock()
    request.is_disconnected = AsyncMock(return_value=False)
    return request


async def _open(printer_id: int, token: str):
    response = await camera.camera_stream(printer_id, _request(), fps=5, opener=await _stream_opener(printer_id, token))
    stream = response.body_iterator
    await anext(stream)
    return stream


async def _ended(stream) -> bool:
    try:
        await asyncio.wait_for(anext(stream), 2)
    except StopAsyncIteration:
        return True
    return False


# --- Opening ---------------------------------------------------------------


async def test_a_user_watches_their_own_print(async_client, friend, printer, db_session):
    user_id, jwt = friend
    run = await _start(db_session, printer, user_id)
    token = await _mint(async_client, jwt)

    opener = await _stream_opener(printer, token)
    assert opener.own_run_id == run

    stream = await _open(printer, token)
    assert not await _ended(stream)
    await stream.aclose()


async def test_another_users_print_is_refused(async_client, friend, other, printer, db_session):
    _, jwt = friend
    await _start(db_session, printer, other[0])

    assert await _refused(printer, await _mint(async_client, jwt))


async def test_no_open_run_is_refused(async_client, friend, printer):
    assert await _refused(printer, await _mint(async_client, friend[1]))


async def test_a_run_that_ended_is_refused(async_client, friend, printer, db_session):
    user_id, jwt = friend
    run = await _start(db_session, printer, user_id)
    await _end(db_session, run)

    assert await _refused(printer, await _mint(async_client, jwt))


async def test_a_print_without_a_queue_job_is_no_ones(async_client, friend, printer, db_session):
    """Started on the printer's screen or through a virtual printer: the run's
    own created_by_id (copied from the archive) does not make it theirs."""
    user_id, jwt = friend
    await _start(db_session, printer, user_id, queued=False)

    assert await _refused(printer, await _mint(async_client, jwt))


async def test_a_queue_job_without_an_owner_is_no_ones(async_client, friend, printer, db_session):
    await _start(db_session, printer, None)

    assert await _refused(printer, await _mint(async_client, friend[1]))


async def test_a_reprint_counts_as_whoever_queued_it(async_client, friend, other, printer, db_session):
    """The run carries the archive's uploader; the queue job's owner decides."""
    user_id, jwt = friend
    run = await _start(db_session, printer, other[0])
    await db_session.execute(
        text(
            "UPDATE print_queue SET created_by_id = :u WHERE id = (SELECT queue_item_id FROM print_log_entries WHERE id = :r)"
        ),
        {"u": user_id, "r": run},
    )
    await db_session.commit()

    assert (await _stream_opener(printer, await _mint(async_client, jwt))).own_run_id == run
    assert await _refused(printer, await _mint(async_client, other[1]))


async def test_a_user_without_either_permission_gets_no_token(async_client, admin_jwt, printer, db_session):
    group = await _group(async_client, admin_jwt, "Nothing", ["printers:read"])
    user_id, jwt = await _user(async_client, admin_jwt, "nocam", [group])
    await _start(db_session, printer, user_id)

    response = await async_client.post("/api/v1/printers/camera/stream-token", headers=_auth(jwt))
    assert response.status_code == 403
    assert (await async_client.get(f"/api/v1/printers/{printer}/camera/status", headers=_auth(jwt))).status_code == 403
    assert (await async_client.get(f"/api/v1/printers/{printer}/camera/access", headers=_auth(jwt))).status_code == 403


async def test_printer_scope_still_applies(async_client, admin_jwt, printer, db_session):
    """Their own print on a printer their groups do not include: still a 404."""
    elsewhere = await _printer(db_session, "OWN-CAM-2")
    perms = await _group(async_client, admin_jwt, "OwnCam", ["camera:view_own", "printers:read"])
    team = await _group(async_client, admin_jwt, "Team", [], restrict_printers=True, printer_ids=[elsewhere])
    user_id, jwt = await _user(async_client, admin_jwt, "scoped", [perms, team])
    await _start(db_session, printer, user_id)
    token = await _mint(async_client, jwt)

    with pytest.raises(HTTPException) as refused:
        await _stream_opener(printer, token)
    assert refused.value.status_code == 404
    status = await async_client.get(f"/api/v1/printers/{printer}/camera/status", headers=_auth(jwt))
    assert status.status_code == 404


@pytest.mark.parametrize("print_on_it", ["another user's", "none"])
async def test_outside_their_printers_the_stream_and_snapshot_are_a_404(
    async_client, admin_jwt, other, printer, db_session, print_on_it
):
    """A good token on a printer outside their groups' printers is a 404 whatever runs there,
    not the 403 of someone else's print, which would tell them the printer exists."""
    elsewhere = await _printer(db_session, "OWN-CAM-3")
    perms = await _group(async_client, admin_jwt, "OwnCam", ["camera:view_own", "printers:read"])
    team = await _group(async_client, admin_jwt, "Team", [], restrict_printers=True, printer_ids=[elsewhere])
    _user_id, jwt = await _user(async_client, admin_jwt, "scoped", [perms, team])
    if print_on_it == "another user's":
        await _start(db_session, printer, other[0])
    token = await _mint(async_client, jwt)

    async def snapshot(_printer_id, _printer):
        return Response(content=b"jpeg", media_type="image/jpeg")

    with patch("backend.app.api.routes.camera._snapshot_response", snapshot):
        for route in ("stream", "snapshot"):
            response = await async_client.get(f"/api/v1/printers/{printer}/camera/{route}?token={token}")
            assert response.status_code == 404, (route, response.status_code, response.text)


# --- Ending ----------------------------------------------------------------


async def test_the_stream_ends_when_the_print_ends(async_client, friend, printer, db_session, monkeypatch):
    """At once, not at the next re-check."""
    monkeypatch.setattr(camera, "STREAM_RECHECK_SECONDS", 3600.0)
    user_id, jwt = friend
    await _start(db_session, printer, user_id)
    stream = await _open(printer, await _mint(async_client, jwt))

    camera_own_view.print_changed(printer)  # the print's end, seen by on_print_complete

    assert await _ended(stream)


async def test_the_stream_ends_when_a_new_print_starts(async_client, friend, printer, db_session, monkeypatch):
    monkeypatch.setattr(camera, "STREAM_RECHECK_SECONDS", 3600.0)
    user_id, jwt = friend
    await _start(db_session, printer, user_id)
    stream = await _open(printer, await _mint(async_client, jwt))

    camera_own_view.print_changed(printer)  # on_print_start

    assert await _ended(stream)


async def test_the_re_check_ends_the_stream_once_its_run_has_ended(async_client, friend, printer, db_session):
    """Should the print's end not have been seen (a missed MQTT message)."""
    user_id, jwt = friend
    run = await _start(db_session, printer, user_id)
    stream = await _open(printer, await _mint(async_client, jwt))

    await _end(db_session, run)

    assert await _ended(stream)


async def test_the_re_check_ends_the_stream_when_another_run_of_theirs_started(
    async_client, friend, printer, db_session
):
    """Theirs too, but not the print the stream was opened for."""
    user_id, jwt = friend
    run = await _start(db_session, printer, user_id)
    stream = await _open(printer, await _mint(async_client, jwt))

    await _end(db_session, run)
    await _start(db_session, printer, user_id)

    assert await _ended(stream)


async def test_the_re_check_ends_the_stream_when_the_job_changes_hands(
    async_client, friend, other, printer, db_session
):
    user_id, jwt = friend
    await _start(db_session, printer, user_id)
    stream = await _open(printer, await _mint(async_client, jwt))

    await db_session.execute(text("UPDATE print_queue SET created_by_id = :u"), {"u": other[0]})
    await db_session.commit()

    assert await _ended(stream)


async def test_losing_camera_view_own_ends_the_stream(async_client, admin_jwt, friend, friends, printer, db_session):
    user_id, jwt = friend
    await _start(db_session, printer, user_id)
    token = await _mint(async_client, jwt)
    stream = await _open(printer, token)

    changed = await async_client.patch(
        f"/api/v1/groups/{friends}", headers=_auth(admin_jwt), json={"permissions": ["printers:read"]}
    )
    assert changed.status_code == 200, changed.text

    assert await _ended(stream)
    assert await _refused(printer, token)


async def test_a_valid_own_stream_keeps_running(async_client, friend, printer, db_session):
    user_id, jwt = friend
    await _start(db_session, printer, user_id)
    stream = await _open(printer, await _mint(async_client, jwt))

    assert not await _ended(stream)
    assert not await _ended(stream)
    await stream.aclose()


async def test_print_handlers_end_own_streams_before_and_after():
    """Before: the stream ends at once. After: one reopened while the handler
    ran could still have found the run it was about to end or replace."""
    seen: list[tuple[int, bool]] = []

    @camera_own_view.ends_own_camera_views(starts_print=False)
    async def handler(printer_id, _data):
        seen.append((camera_own_view.print_changes(printer_id), camera_own_view.print_unsettled(printer_id)))
        raise RuntimeError("handler failed")

    before = camera_own_view.print_changes(4242)
    with pytest.raises(RuntimeError):
        await handler(4242, {})

    assert seen == [(before + 1, True)]
    assert camera_own_view.print_changes(4242) == before + 2
    assert not camera_own_view.print_unsettled(4242)


async def test_the_print_complete_handler_itself_ends_own_streams(
    async_client, friend, printer, db_session, monkeypatch
):
    """Whoever calls it: the printer manager's callback, or
    reconcile_stale_active_prints closing a print at reconnect."""
    from backend.app import main

    monkeypatch.setattr(camera, "STREAM_RECHECK_SECONDS", 3600.0)
    user_id, jwt = friend
    await _start(db_session, printer, user_id)
    token = await _mint(async_client, jwt)
    stream = await _open(printer, token)
    refused_meanwhile: list[bool] = []

    async def close_out(printer_id, _data):
        refused_meanwhile.append(await _refused(printer_id, token))

    with patch.object(main, "_close_out_print", close_out):
        await main.on_print_complete(printer, {"status": "completed"})

    assert refused_meanwhile == [True]
    assert await _ended(stream)


async def test_a_stale_run_is_no_ones_once_another_print_starts(
    async_client, friend, other, printer, db_session, monkeypatch
):
    """The friend's print ended unseen, so its run is still open, and another
    user's print starts. Until that print's run is written (after its file is
    downloaded), the run still open is the friend's: they must not watch."""
    from backend.app import main
    from backend.app.services.print_log import open_run

    monkeypatch.setattr(camera, "STREAM_RECHECK_SECONDS", 3600.0)
    user_id, jwt = friend
    await _start(db_session, printer, user_id)
    token = await _mint(async_client, jwt)
    stream = await _open(printer, token)
    refused_meanwhile: list[bool] = []

    def downloading(printer_id):
        # Where the handler would go on to fetch the file: nothing is anyone's.
        refused_meanwhile.append(camera_own_view.print_unsettled(printer_id))
        raise RuntimeError("stop the start handler here")

    with (
        patch.object(main.octoeverywhere_detection_service, "reset_printer", downloading),
        pytest.raises(RuntimeError),
    ):
        await main.on_print_start(printer, {})

    assert refused_meanwhile == [True]
    assert await _ended(stream)
    # The start handler is done, but the new print's run is not written yet.
    assert await _refused(printer, token)

    # The other user's print gets its run: the friend's stale one is dropped.
    archive = PrintArchive(
        printer_id=printer,
        filename="b.3mf",
        file_path="archives/b.3mf",
        file_size=1,
        print_name="b",
        status="printing",
        started_at=utcnow_naive(),
    )
    db_session.add(archive)
    await db_session.flush()
    db_session.add(PrintQueueItem(printer_id=printer, archive_id=archive.id, status="printing", created_by_id=other[0]))
    await db_session.flush()
    await open_run(db_session, archive, printer_id=printer)
    await db_session.commit()

    assert await _refused(printer, token)
    assert not await _refused(printer, await _mint(async_client, other[1]))


async def test_a_queued_print_is_its_owners_through_the_real_run_start(async_client, friend, printer, db_session):
    """The scheduler's queue item, marked printing, and the run the print
    start writes for it (main._open_run_for -> open_run): the run carries the
    queue item, so the print is the queue item owner's."""
    from backend.app import main

    user_id, jwt = friend
    archive = PrintArchive(
        printer_id=printer,
        filename="a.3mf",
        file_path="archives/a.3mf",
        file_size=1,
        print_name="a",
        status="printing",
        started_at=utcnow_naive(),
    )
    db_session.add(archive)
    await db_session.flush()
    item = PrintQueueItem(printer_id=printer, archive_id=archive.id, status="printing", created_by_id=user_id)
    db_session.add(item)
    await db_session.commit()
    item_id = item.id
    camera_own_view._awaiting_run.add(printer)  # as the print start leaves it

    await main._open_run_for(archive.id, printer)

    from backend.app.services.print_log import open_run_on_printer

    db_session.expire_all()
    run = await open_run_on_printer(db_session, printer)
    assert run is not None and run.queue_item_id == item_id
    assert (await _stream_opener(printer, await _mint(async_client, jwt))).own_run_id == run.id


# --- camera:view is unchanged ----------------------------------------------


async def test_camera_view_watches_any_print_and_is_not_ended_by_print_changes(
    async_client, watcher, other, printer, db_session, monkeypatch
):
    monkeypatch.setattr(camera, "STREAM_RECHECK_SECONDS", 3600.0)
    run = await _start(db_session, printer, other[0])
    token = await _mint(async_client, watcher[1])

    opener = await _stream_opener(printer, token)
    assert opener.own_run_id is None
    stream = await _open(printer, token)

    camera_own_view.print_changed(printer)
    await _end(db_session, run)

    assert not await _ended(stream)
    await stream.aclose()


async def test_camera_view_needs_no_print(async_client, watcher, printer):
    token = await _mint(async_client, watcher[1])

    assert not await _refused(printer, token)
    access = await async_client.get(f"/api/v1/printers/{printer}/camera/access", headers=_auth(watcher[1]))
    assert access.json() == {"allowed": True}
    status = await async_client.get(f"/api/v1/printers/{printer}/camera/status", headers=_auth(watcher[1]))
    assert status.status_code == 200


# --- The other camera routes ------------------------------------------------


async def test_status_stop_and_access_follow_the_print(async_client, friend, other, printer, db_session):
    user_id, jwt = friend
    headers = _auth(jwt)

    async def answers() -> tuple[int, int, dict]:
        status = await async_client.get(f"/api/v1/printers/{printer}/camera/status", headers=headers)
        stop = await async_client.post(f"/api/v1/printers/{printer}/camera/stop", headers=headers)
        access = await async_client.get(f"/api/v1/printers/{printer}/camera/access", headers=headers)
        assert access.status_code == 200, access.text
        return status.status_code, stop.status_code, access.json()

    assert await answers() == (403, 403, {"allowed": False})  # no print

    theirs = await _start(db_session, printer, other[0])
    assert await answers() == (403, 403, {"allowed": False})

    await _end(db_session, theirs)
    await _start(db_session, printer, user_id)
    assert await answers() == (200, 200, {"allowed": True})


async def test_the_snapshot_follows_the_print(async_client, friend, other, printer, db_session):
    user_id, jwt = friend
    token = await _mint(async_client, jwt)

    async def snapshot(_printer_id, _printer):
        return Response(content=b"jpeg", media_type="image/jpeg")

    with patch("backend.app.api.routes.camera._snapshot_response", snapshot):
        url = f"/api/v1/printers/{printer}/camera/snapshot?token={token}"
        theirs = await _start(db_session, printer, other[0])
        refused = await async_client.get(url)
        # 403: the token is good, so the browser must not mint another one.
        assert refused.status_code == 403
        assert refused.json()["detail"] == auth.CAMERA_NOT_OWN_PRINT

        await _end(db_session, theirs)
        await _start(db_session, printer, user_id)
        response = await async_client.get(url)
        assert response.status_code == 200, response.text


async def test_camera_view_only_routes_refuse_camera_view_own(async_client, friend, printer, db_session):
    """Plate detection, external camera tests, Cam Wall and long-lived tokens
    stay camera:view only, during one's own print too."""
    user_id, jwt = friend
    await _start(db_session, printer, user_id)
    headers = _auth(jwt)
    token = await _mint(async_client, jwt)

    assert await auth.camera_stream_access(token) is None  # plate reference thumbnails' token check
    assert await auth.verify_camera_stream_token(token) is None
    for method, url in [
        ("get", f"/api/v1/printers/{printer}/camera/check-plate"),
        ("get", f"/api/v1/printers/{printer}/camera/plate-detection/status"),
        ("get", f"/api/v1/printers/{printer}/camera/test"),
        ("post", f"/api/v1/printers/{printer}/camera/external/test"),
        ("get", "/api/v1/auth/tokens"),
    ]:
        response = await getattr(async_client, method)(url, headers=headers)
        assert response.status_code == 403, (url, response.status_code)
    reference = await async_client.get(
        f"/api/v1/printers/{printer}/camera/plate-detection/references/0/thumbnail?token={token}"
    )
    assert reference.status_code == 401


async def test_camera_access_of_a_missing_printer_is_a_404(async_client, friend, watcher):
    for jwt in (friend[1], watcher[1]):
        response = await async_client.get("/api/v1/printers/999/camera/access", headers=_auth(jwt))
        assert response.status_code == 404


@pytest.mark.parametrize("url", ["/api/v1/printers/camera/stream-token", "/api/v1/printers/{printer}/camera/access"])
async def test_a_key_without_status_access_is_told_which_scope_it_lacks(async_client, admin_jwt, printer, url):
    """With camera:view_own listed first, the any-of check reports camera:view's
    scope (can_read_status), not "administrative operations"."""
    created = await async_client.post(
        "/api/v1/api-keys/", headers=_auth(admin_jwt), json={"name": "nostatus", "can_read_status": False}
    )
    assert created.status_code in (200, 201), created.text
    headers = {"X-API-Key": created.json()["key"]}
    url = url.format(printer=printer)
    response = await (async_client.post if url.endswith("stream-token") else async_client.get)(url, headers=headers)

    assert response.status_code == 403
    assert "can_read_status" in response.text


async def test_api_keys_cannot_hold_camera_view_own():
    from backend.app.core.permissions import Permission

    assert Permission.CAMERA_VIEW_OWN in auth._APIKEY_DENIED_PERMISSIONS
    assert Permission.CAMERA_VIEW_OWN not in auth._APIKEY_SCOPE_BY_PERMISSION
