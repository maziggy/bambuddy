"""Timelapses can be kept on the printer after archiving (#2842).

Since #2704 a timelapse was deleted from the printer as soon as its download to
the archive was size-checked, with no way to keep it. Users who move the videos
off the card themselves (FTP, the printer's file manager) lost that option. A
setting now decides; it is off by default, so the printer keeps its videos
unless the delete is turned on.
"""

from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.models.settings import Settings
from backend.app.services.bambu_ftp import DeleteResult, delete_archived_timelapse
from backend.tests.integration.test_printers_api import _patch_async_session_to

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

VIDEO = "/timelapse/video_2026-12-18_10-00-00.mp4"


async def _set(db_session: AsyncSession, value: str) -> None:
    db_session.add(Settings(key="delete_timelapse_from_printer", value=value))
    await db_session.commit()


async def _delete(db_session: AsyncSession, *, verified: bool = True) -> tuple[bool, AsyncMock]:
    ftp_delete = AsyncMock(return_value=DeleteResult.DELETED)
    with (
        patch("backend.app.services.bambu_ftp.delete_file_async", ftp_delete),
        _patch_async_session_to(db_session),
    ):
        result = await delete_archived_timelapse("192.0.2.10", "code", VIDEO, verified=verified, printer_name="P1S")
    return result, ftp_delete


class TestDeleteAfterArchiving:
    async def test_kept_by_default(self, db_session: AsyncSession):
        result, ftp_delete = await _delete(db_session)

        assert result is False
        ftp_delete.assert_not_awaited()

    async def test_deleted_when_turned_on(self, db_session: AsyncSession):
        await _set(db_session, "true")

        result, ftp_delete = await _delete(db_session)

        assert result is True and ftp_delete.await_count == 1

    async def test_kept_when_turned_off(self, db_session: AsyncSession):
        await _set(db_session, "false")

        result, ftp_delete = await _delete(db_session)

        assert result is False
        ftp_delete.assert_not_awaited()

    async def test_kept_when_the_setting_cannot_be_read(self):
        """The delete cannot be undone: an unreadable setting keeps the video."""
        ftp_delete = AsyncMock(return_value=DeleteResult.DELETED)
        with (
            patch("backend.app.services.bambu_ftp.delete_file_async", ftp_delete),
            patch("backend.app.core.database.async_session", side_effect=RuntimeError("db down")),
        ):
            result = await delete_archived_timelapse("192.0.2.10", "code", VIDEO, verified=True)

        assert result is False
        ftp_delete.assert_not_awaited()

    async def test_an_unchecked_download_is_still_kept_when_turned_on(self, db_session: AsyncSession):
        await _set(db_session, "true")

        result, ftp_delete = await _delete(db_session, verified=False)

        assert result is False
        ftp_delete.assert_not_awaited()


class TestSettingsApi:
    async def test_the_setting_round_trips_as_a_boolean(self, async_client: AsyncClient):
        default = (await async_client.get("/api/v1/settings/")).json()
        assert default["delete_timelapse_from_printer"] is False

        saved = await async_client.put("/api/v1/settings/", json={"delete_timelapse_from_printer": True})
        assert saved.status_code == 200

        again = (await async_client.get("/api/v1/settings/")).json()
        assert again["delete_timelapse_from_printer"] is True

    async def test_null_is_refused(self, async_client: AsyncClient):
        response = await async_client.put("/api/v1/settings/", json={"delete_timelapse_from_printer": None})

        assert response.status_code == 422
