"""Encrypt existing credentials after schema upgrades and before serving requests."""

import json
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from backend.app.core.encryption import encrypt_secret, is_encryption_active

_BATCH_SIZE = 128
_STORED_PREFIX = "fernet:"


def _encrypt_plaintext(value: str) -> str:
    if value.startswith(_STORED_PREFIX):
        return value
    return encrypt_secret(value) or value


def _encrypt_provider_secrets(value: str) -> str:
    from backend.app.services.secret_fields import encrypt_notification_config

    try:
        stored = json.loads(value)
    except ValueError:
        # Keep malformed provider configurations available for repair.
        return value
    if not isinstance(stored, dict):
        return value
    candidates = {
        key: item
        for key, item in stored.items()
        if isinstance(item, str) and item and not item.startswith(_STORED_PREFIX)
    }
    encrypted = encrypt_notification_config(candidates)
    return json.dumps(stored | encrypted) if encrypted != candidates else value


async def _migrate_column(conn: AsyncConnection, column, transform: Callable[[str], str], *, filter_by=None) -> None:
    table = column.table
    key = table.c.id
    query = select(key, column).where(column.is_not(None), column != "").order_by(key).limit(_BATCH_SIZE)
    if transform is _encrypt_plaintext:
        query = query.where(~column.startswith(_STORED_PREFIX))
    if filter_by is not None:
        query = query.where(filter_by)

    last_id = None
    while True:
        batch = query if last_id is None else query.where(key > last_id)
        rows = (await conn.execute(batch)).all()
        if not rows:
            return
        for row_id, stored in rows:
            updated = transform(stored)
            if updated != stored:
                # A concurrent edit can supersede the value read by this transaction.
                await conn.execute(table.update().where(key == row_id, column == stored).values({column: updated}))
        last_id = rows[-1][0]


async def migrate_credentials_at_rest(conn: AsyncConnection) -> None:
    """Upgrade nonempty legacy values while keeping the existing key lifecycle."""
    from backend.app.models.github_backup import GitHubBackupConfig
    from backend.app.models.notification import NotificationProvider
    from backend.app.models.printer import Printer
    from backend.app.models.settings import Settings
    from backend.app.models.smart_plug import SmartPlug
    from backend.app.models.user import User
    from backend.app.models.virtual_printer import VirtualPrinter
    from backend.app.services.secret_fields import ENCRYPTED_SETTING_KEYS

    if not is_encryption_active():
        return
    for model, names in (
        (GitHubBackupConfig, ("access_token",)),
        (Printer, ("access_code",)),
        (SmartPlug, ("password", "rest_headers")),
        (User, ("cloud_token", "orca_cloud_token", "orca_cloud_refresh_token")),
        (VirtualPrinter, ("access_code",)),
    ):
        for name in names:
            await _migrate_column(conn, model.__table__.c[name], _encrypt_plaintext)
    setting = Settings.__table__.c
    await _migrate_column(conn, setting.value, _encrypt_plaintext, filter_by=setting.key.in_(ENCRYPTED_SETTING_KEYS))
    await _migrate_column(conn, NotificationProvider.__table__.c.config, _encrypt_provider_secrets)
