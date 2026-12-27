"""Marking a plate clear writes who did it to the log (#4130).

Only the access log showed ``POST /printers/1/clear-plate``: no printer name,
no user. The route now logs the printer and the caller: the username, the
API key's name (never the key or its prefix), or that authentication is off.
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from backend.app.core.auth import generate_api_key, get_password_hash
from backend.app.models.api_key import APIKey
from backend.app.models.printer import Printer
from backend.app.models.settings import Settings
from backend.app.models.user import User

PASSWORD = "Plateclear1!"
LOGGER = "backend.app.api.routes.printers"

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _set(db_session, key: str, value: str) -> None:
    row = await db_session.scalar(select(Settings).where(Settings.key == key))
    if row is None:
        db_session.add(Settings(key=key, value=value))
    else:
        row.value = value


@pytest.fixture
async def printer(db_session):
    printer = Printer(
        name="TacoPrinter", ip_address="192.168.9.30", serial_number="00M00A4130000001", access_code="12345678"
    )
    db_session.add(printer)
    await db_session.commit()
    return printer


@pytest.fixture
async def auth_on(db_session):
    await _set(db_session, "auth_enabled", "true")
    await _set(db_session, "advanced_auth_enabled", "false")
    admin = User(username="alice", password_hash=get_password_hash(PASSWORD), role="admin", is_active=True)
    db_session.add(admin)
    await db_session.commit()
    return admin


async def _key(db_session, owner_id: int | None) -> tuple[dict[str, str], str, str]:
    full_key, key_hash, key_prefix = generate_api_key()
    db_session.add(
        APIKey(
            name="farm-bot",
            key_hash=key_hash,
            key_prefix=key_prefix,
            user_id=owner_id,
            can_control_printer=True,
            can_read_status=True,
        )
    )
    await db_session.commit()
    return {"X-API-Key": full_key}, full_key, key_prefix


async def _clear(client: AsyncClient, printer_id: int, headers: dict[str, str] | None = None):
    from backend.app.services.print_scheduler import scheduler

    with (
        patch("backend.app.api.routes.printers.printer_manager.is_awaiting_plate_clear", return_value=True),
        patch("backend.app.api.routes.printers.printer_manager.set_awaiting_plate_clear"),
        patch.object(scheduler, "wake", MagicMock()),
    ):
        return await client.post(f"/api/v1/printers/{printer_id}/clear-plate", headers=headers or {})


def _lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and "Plate marked clear" in r.getMessage()]


async def test_auth_off(async_client: AsyncClient, printer, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)

    response = await _clear(async_client, printer.id)

    assert response.status_code == 200, response.text
    assert _lines(caplog) == [f"Plate marked clear on printer TacoPrinter (ID {printer.id}) (authentication off)"]


async def test_a_user(async_client: AsyncClient, printer, auth_on, caplog):
    login = await async_client.post("/api/v1/auth/login", json={"username": "alice", "password": PASSWORD})
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    caplog.set_level(logging.INFO, logger=LOGGER)

    response = await _clear(async_client, printer.id, headers)

    assert response.status_code == 200, response.text
    assert _lines(caplog) == [f"Plate marked clear on printer TacoPrinter (ID {printer.id}) by alice"]


async def test_an_api_key_with_an_owner(async_client: AsyncClient, db_session, printer, auth_on, caplog):
    headers, full_key, key_prefix = await _key(db_session, auth_on.id)
    caplog.set_level(logging.INFO, logger=LOGGER)

    response = await _clear(async_client, printer.id, headers)

    assert response.status_code == 200, response.text
    lines = _lines(caplog)
    assert lines == [f'Plate marked clear on printer TacoPrinter (ID {printer.id}) by API key "farm-bot" (owner alice)']
    assert full_key not in caplog.text
    assert key_prefix.rstrip(".") not in lines[0]


async def test_an_api_key_without_an_owner(async_client: AsyncClient, db_session, printer, auth_on, caplog):
    headers, _full_key, _prefix = await _key(db_session, None)
    caplog.set_level(logging.INFO, logger=LOGGER)

    response = await _clear(async_client, printer.id, headers)

    assert response.status_code == 200, response.text
    assert _lines(caplog) == [
        f'Plate marked clear on printer TacoPrinter (ID {printer.id}) by API key "farm-bot" (no owner)'
    ]


async def test_a_refused_clear_logs_nothing(async_client: AsyncClient, printer, caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    with patch("backend.app.api.routes.printers.printer_manager.is_awaiting_plate_clear", return_value=False):
        response = await async_client.post(f"/api/v1/printers/{printer.id}/clear-plate")

    assert response.status_code == 400
    assert _lines(caplog) == []


async def test_the_outcome_prompt_answered_as_good(async_client: AsyncClient, db_session, printer, caplog):
    await _set(db_session, "confirm_default_good_on_plate_clear", "true")
    await db_session.commit()
    caplog.set_level(logging.INFO, logger=LOGGER)
    with patch(
        "backend.app.services.print_confirmation.resolve_pending_confirmation_as_good", AsyncMock(return_value=77)
    ):
        response = await _clear(async_client, printer.id)

    assert response.status_code == 200, response.text
    assert f"Plate clear on printer {printer.id} answered the outcome prompt of archive 77 as good" in caplog.text
