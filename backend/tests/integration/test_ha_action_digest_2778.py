"""An HA action provider sends no daily digest (#2778).

The digest would run the service once more at the digest time, with nothing
to fill its placeholders. Events queued before the provider became an action
are dropped instead of being sent.
"""

import json
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.app.models.notification import NotificationDigestQueue, NotificationProvider
from backend.app.services.notification_service import notification_service

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]


async def _provider_with_queue(db_session, config: dict) -> int:
    provider = NotificationProvider(
        name="ha",
        provider_type="homeassistant",
        enabled=True,
        config=json.dumps(config),
        daily_digest_enabled=True,
        daily_digest_time="07:00",
    )
    db_session.add(provider)
    await db_session.flush()
    db_session.add(
        NotificationDigestQueue(provider_id=provider.id, event_type="print_complete", title="Done", message="Done")
    )
    await db_session.commit()
    return provider.id


async def _run_digest(test_engine, provider_id: int) -> AsyncMock:
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    send = AsyncMock(return_value=(True, ""))
    with (
        patch("backend.app.core.database.async_session", maker),
        patch.object(notification_service, "_send_homeassistant", send),
    ):
        await notification_service.send_digest(provider_id)
    return send


async def _queued(db_session, provider_id: int) -> int:
    db_session.expire_all()
    rows = await db_session.scalars(
        select(NotificationDigestQueue).where(NotificationDigestQueue.provider_id == provider_id)
    )
    return len(rows.all())


async def test_action_provider_sends_no_digest_and_drops_the_queue(test_engine, db_session):
    provider_id = await _provider_with_queue(db_session, {"mode": "action", "service": "light.turn_off"})

    send = await _run_digest(test_engine, provider_id)

    send.assert_not_called()
    assert await _queued(db_session, provider_id) == 0


async def test_notification_provider_still_sends_its_digest(test_engine, db_session):
    provider_id = await _provider_with_queue(db_session, {"service": "notify.mobile_app_x"})

    send = await _run_digest(test_engine, provider_id)

    send.assert_called_once()
    assert await _queued(db_session, provider_id) == 0
