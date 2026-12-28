"""A file or job may declare that it clears its own build plate (#630).

The plate-clear gate used to be a printer property only, so a file whose own
end G-code empties the plate still waited for a human confirmation, and a job
that never clears anything started on an occupied plate once the printer
setting was off. The declaration now lives on the file and on the job, and the
completion handler reads it from the queue item the finished run belongs to.
"""

from __future__ import annotations

import zipfile

import pytest
from fastapi import HTTPException
from httpx import AsyncClient

from backend.app.core.config import settings
from backend.app.models.library import LibraryFile
from backend.app.models.print_queue import PrintQueueItem
from backend.app.models.settings import Settings
from backend.app.services import plate_clear, plate_clear_finish

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _isolated_plate_overrides():
    """The plate-clear overrides are process state; restore them after each test."""
    saved = dict(plate_clear._overrides)
    yield
    plate_clear.load_overrides(saved)


def _sliced_file(tmp_path, name: str = "Bracket.3mf"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "G90\n")
    return path


async def _library_file(db_session, path, **kwargs) -> LibraryFile:
    row = LibraryFile(
        filename=path.name,
        file_path=str(path),
        file_size=path.stat().st_size,
        file_type="3mf",
        **kwargs,
    )
    db_session.add(row)
    await db_session.commit()
    await db_session.refresh(row)
    return row


@pytest.mark.asyncio
async def test_a_job_inherits_its_files_plate_declaration(
    async_client: AsyncClient, db_session, printer_factory, tmp_path, monkeypatch
):
    printer = await printer_factory()
    file = await _library_file(db_session, _sliced_file(tmp_path), clears_plate=True)
    monkeypatch.setattr(settings, "base_dir", tmp_path)

    response = await async_client.post("/api/v1/queue/", json={"library_file_id": file.id, "printer_id": printer.id})

    assert response.status_code == 200, response.text
    assert response.json()["clears_plate"] is True


@pytest.mark.asyncio
async def test_an_explicit_false_wins_over_the_file(
    async_client: AsyncClient, db_session, printer_factory, tmp_path, monkeypatch
):
    printer = await printer_factory()
    file = await _library_file(db_session, _sliced_file(tmp_path), clears_plate=True)
    monkeypatch.setattr(settings, "base_dir", tmp_path)

    response = await async_client.post(
        "/api/v1/queue/", json={"library_file_id": file.id, "printer_id": printer.id, "clears_plate": False}
    )

    assert response.status_code == 200, response.text
    assert response.json()["clears_plate"] is False


@pytest.mark.asyncio
async def test_a_file_that_declares_nothing_produces_a_plain_job(
    async_client: AsyncClient, db_session, printer_factory, tmp_path, monkeypatch
):
    printer = await printer_factory()
    file = await _library_file(db_session, _sliced_file(tmp_path))
    monkeypatch.setattr(settings, "base_dir", tmp_path)

    response = await async_client.post("/api/v1/queue/", json={"library_file_id": file.id, "printer_id": printer.id})

    assert response.status_code == 200, response.text
    assert response.json()["clears_plate"] is False


@pytest.mark.asyncio
async def test_the_file_declaration_is_editable(async_client: AsyncClient, db_session, tmp_path):
    file = await _library_file(db_session, _sliced_file(tmp_path))
    file_id = file.id

    updated = await async_client.put(f"/api/v1/library/files/{file_id}", json={"clears_plate": True})

    assert updated.status_code == 200, updated.text
    assert updated.json()["clears_plate"] is True
    # Plain id above: after expire_all() an attribute access would need a database
    # round trip, which raises MissingGreenlet outside greenlet_spawn.
    db_session.expire_all()
    assert (await db_session.get(LibraryFile, file_id)).clears_plate is True


@pytest.mark.asyncio
async def test_a_pending_job_can_be_corrected_in_place(
    async_client: AsyncClient, db_session, printer_factory, tmp_path, monkeypatch
):
    printer = await printer_factory()
    file = await _library_file(db_session, _sliced_file(tmp_path))
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    created = await async_client.post("/api/v1/queue/", json={"library_file_id": file.id, "printer_id": printer.id})
    assert created.status_code == 200, created.text

    patched = await async_client.patch(f"/api/v1/queue/{created.json()['id']}", json={"clears_plate": True})

    assert patched.status_code == 200, patched.text
    assert patched.json()["clears_plate"] is True


class _Actor:
    def __init__(self, allowed: bool) -> None:
        self._allowed = allowed

    def has_permission(self, permission: str) -> bool:
        return self._allowed and permission == "printers:clear_plate"


@pytest.mark.asyncio
async def test_switching_the_flag_on_needs_the_permission(db_session, monkeypatch):
    from backend.app.api import queue_validation

    async def _auth_enabled(_db):
        return True

    monkeypatch.setattr(queue_validation, "is_auth_enabled", _auth_enabled)

    await queue_validation.require_clear_plate_permission(db_session, _Actor(allowed=True))
    with pytest.raises(HTTPException) as denied:
        await queue_validation.require_clear_plate_permission(db_session, _Actor(allowed=False))
    assert denied.value.status_code == 403
    assert "printers:clear_plate" in str(denied.value.detail)
    with pytest.raises(HTTPException):
        await queue_validation.require_clear_plate_permission(db_session, None)


@pytest.mark.asyncio
async def test_the_permission_is_not_asked_for_with_auth_disabled(db_session, monkeypatch):
    from backend.app.api import queue_validation

    async def _auth_disabled(_db):
        return False

    monkeypatch.setattr(queue_validation, "is_auth_enabled", _auth_disabled)

    # No actor at all: a single-user installation must keep working.
    await queue_validation.require_clear_plate_permission(db_session, None)


def test_the_printer_setting_decides_on_its_own():
    plate_clear.load_overrides({7: True, 8: False})

    # The printer's own setting wins in both directions, whatever the file says.
    assert plate_clear.finish_requires_confirmation(7, False, job_clears_plate=True) is True
    assert plate_clear.finish_requires_confirmation(8, True, job_clears_plate=False) is False


def test_an_unset_printer_follows_the_app_and_the_file():
    plate_clear.load_overrides({})

    assert plate_clear.finish_requires_confirmation(1, True, job_clears_plate=False) is True
    # A file that empties the plate itself needs no confirmation.
    assert plate_clear.finish_requires_confirmation(1, True, job_clears_plate=True) is False
    # With the app setting off, the file cannot conjure a confirmation.
    assert plate_clear.finish_requires_confirmation(1, False, job_clears_plate=False) is False
    plate_clear.load_overrides({})


@pytest.mark.asyncio
async def test_a_job_that_was_corrected_decides_for_itself(
    async_client: AsyncClient, db_session, printer_factory, tmp_path, monkeypatch
):
    """The client's own value must survive the candidate swap at dispatch (#630)."""
    printer = await printer_factory()
    file = await _library_file(db_session, _sliced_file(tmp_path), clears_plate=True)
    monkeypatch.setattr(settings, "base_dir", tmp_path)
    created = await async_client.post("/api/v1/queue/", json={"library_file_id": file.id, "printer_id": printer.id})
    assert created.status_code == 200, created.text
    db_session.expire_all()
    inherited = await db_session.get(PrintQueueItem, created.json()["id"])
    assert (inherited.clears_plate, inherited.clears_plate_explicit) == (True, False)

    patched = await async_client.patch(f"/api/v1/queue/{created.json()['id']}", json={"clears_plate": False})

    assert patched.status_code == 200, patched.text
    db_session.expire_all()
    corrected = await db_session.get(PrintQueueItem, created.json()["id"])
    assert (corrected.clears_plate, corrected.clears_plate_explicit) == (False, True)


@pytest.mark.asyncio
async def test_a_copied_job_keeps_its_plate_declaration(db_session, printer_factory):
    from backend.app.services.print_batch import add_queue_item_clone

    printer = await printer_factory()
    source = PrintQueueItem(
        printer_id=printer.id, status="pending", position=1, clears_plate=True, clears_plate_explicit=True
    )
    db_session.add(source)
    await db_session.commit()
    await db_session.refresh(source, ["variants"])

    clone = await add_queue_item_clone(db_session, source, position=2, created_by_id=None)

    assert (clone.clears_plate, clone.clears_plate_explicit) == (True, True)


@pytest.mark.asyncio
async def test_the_library_listing_reports_the_declaration(async_client: AsyncClient, db_session, tmp_path):
    file = await _library_file(db_session, _sliced_file(tmp_path), clears_plate=True)

    response = await async_client.get("/api/v1/library/files")

    assert response.status_code == 200, response.text
    listed = next(row for row in response.json() if row["id"] == file.id)
    assert listed["clears_plate"] is True


@pytest.mark.asyncio
async def test_only_a_finished_run_skips_the_plate_confirmation(
    async_client: AsyncClient, db_session, printer_factory, monkeypatch
):
    """A job that stopped before its clearing G-code still leaves material behind."""
    printer = await printer_factory()
    db_session.add(Settings(key="require_plate_clear", value="true"))
    item = PrintQueueItem(printer_id=printer.id, status="pending", position=1, clears_plate=True)
    db_session.add(item)
    await db_session.commit()
    await db_session.refresh(item)
    plate_clear.load_overrides({})
    asked: list[tuple[int, bool]] = []
    monkeypatch.setattr(
        plate_clear_finish.printer_manager,
        "set_awaiting_plate_clear",
        lambda printer_id, value: asked.append((printer_id, value)),
    )

    await plate_clear_finish.mark_plate_clear_after_print(printer.id, None, item.id, completed=True)
    assert asked == []

    await plate_clear_finish.mark_plate_clear_after_print(printer.id, None, item.id, completed=False)
    assert asked == [(printer.id, True)]
