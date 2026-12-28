"""At-rest encryption for the credentials listed in security issue #605.

Every credential group here follows the same established pattern as the
already-encrypted fields (TOTP secret, OIDC client secret, Lexware keys):

- encrypt-on-write / decrypt-on-read with the shared Fernet key,
- ``fernet:`` prefix distinguishes ciphertext from legacy plaintext rows,
- legacy plaintext rows read back transparently and are encrypted at startup
  with the configured key, or when the value is next written,
- fail-closed: new secret writes are refused without a key unless
  ``MFA_ALLOW_PLAINTEXT_FALLBACK`` is explicitly enabled, and undecryptable
  values raise ``RuntimeError``.

The masking behaviour of the read APIs is unchanged — the tests below pin it
against encrypted storage.
"""

import json

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

import backend.app.core.encryption as enc_mod
from backend.app.core.encryption import decrypt_secret, encrypt_secret
from backend.app.models.github_backup import GitHubBackupConfig
from backend.app.models.notification import NotificationProvider
from backend.app.models.settings import Settings
from backend.app.models.smart_plug import SmartPlug
from backend.app.models.user import User
from backend.app.models.virtual_printer import VirtualPrinter
from backend.app.services.secret_fields import SECRET_PLACEHOLDER, decrypt_setting_value, encrypt_setting_value

PLAINTEXT_CODE = "12345678"


def _other_fernet_token(plaintext: str) -> str:
    """Ciphertext produced under a different key (simulates a key mismatch)."""
    return "fernet:" + Fernet(Fernet.generate_key()).encrypt(plaintext.encode()).decode()


async def _raw_setting(db_session, key: str) -> str | None:
    return await db_session.scalar(select(Settings.value).where(Settings.key == key))


class TestPrinterAccessCode:
    @pytest.mark.integration
    async def test_roundtrip_through_model(self, printer_factory):
        printer = await printer_factory(access_code=PLAINTEXT_CODE)

        assert printer._access_code_enc.startswith("fernet:")
        assert printer.access_code == PLAINTEXT_CODE

    @pytest.mark.integration
    async def test_lazy_plaintext_row_upgrades_on_write(self, printer_factory, db_session):
        printer = await printer_factory(access_code=PLAINTEXT_CODE)
        # Simulate a legacy row written before encryption existed.
        printer._access_code_enc = "99999999"
        await db_session.commit()
        await db_session.refresh(printer)

        # Legacy plaintext reads back transparently.
        assert printer.access_code == "99999999"

        # The next write upgrades the row to ciphertext.
        printer.access_code = "88888888"
        await db_session.commit()
        await db_session.refresh(printer)
        assert printer._access_code_enc.startswith("fernet:")
        assert printer.access_code == "88888888"

    @pytest.mark.integration
    async def test_undecryptable_value_fails_closed(self, printer_factory, db_session):
        printer = await printer_factory(access_code=PLAINTEXT_CODE)
        printer._access_code_enc = _other_fernet_token("stolen-code")
        await db_session.commit()
        await db_session.refresh(printer)

        with pytest.raises(RuntimeError, match="different MFA_ENCRYPTION_KEY"):
            _ = printer.access_code


class TestUserCloudTokens:
    @pytest.mark.integration
    async def test_bambu_and_orca_tokens_roundtrip(self, db_session):
        user = User(username="token-holder")
        user.cloud_token = "bambu-access-token"
        user.orca_cloud_token = "orca-access-token" * 20
        user.orca_cloud_refresh_token = "orca-refresh-token"
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)

        assert user._cloud_token_enc.startswith("fernet:")
        assert user._orca_cloud_token_enc.startswith("fernet:")
        assert user._orca_cloud_refresh_token_enc.startswith("fernet:")
        assert user.cloud_token == "bambu-access-token"
        assert user.orca_cloud_token == "orca-access-token" * 20
        assert user.orca_cloud_refresh_token == "orca-refresh-token"

    @pytest.mark.integration
    async def test_legacy_plaintext_tokens_read_back(self, db_session):
        user = User(username="legacy-token-holder")
        db_session.add(user)
        await db_session.commit()
        # Simulate legacy plaintext columns.
        user._cloud_token_enc = "legacy-plaintext-token"
        user._orca_cloud_token_enc = "legacy-orca-token"
        user._orca_cloud_refresh_token_enc = "legacy-refresh"
        await db_session.commit()
        await db_session.refresh(user)

        assert user.cloud_token == "legacy-plaintext-token"
        assert user.orca_cloud_token == "legacy-orca-token"
        assert user.orca_cloud_refresh_token == "legacy-refresh"


class TestGithubBackupToken:
    @pytest.mark.integration
    async def test_roundtrip_and_lazy_migration(self, db_session):
        config = GitHubBackupConfig(repository_url="https://github.example.test/org/repo.git")
        config.access_token = "ghp_fixture-token"
        db_session.add(config)
        await db_session.commit()
        await db_session.refresh(config)

        assert config._access_token_enc.startswith("fernet:")
        assert config.access_token == "ghp_fixture-token"

        # Lazy upgrade of a legacy plaintext row.
        config._access_token_enc = "legacy-plaintext-pat"
        await db_session.commit()
        await db_session.refresh(config)
        assert config.access_token == "legacy-plaintext-pat"
        config.access_token = "ghp_new-token"
        await db_session.commit()
        await db_session.refresh(config)
        assert config._access_token_enc.startswith("fernet:")
        assert config.access_token == "ghp_new-token"


class TestNotificationProviderConfig:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_config_secrets_encrypted_non_secrets_plain(self, db_session):
        provider = NotificationProvider(
            name="Encrypted telegram",
            provider_type="telegram",
            config=json.dumps({"bot_token": "tg-bot-token", "chat_id": "12345"}),
        )
        db_session.add(provider)
        await db_session.commit()
        await db_session.refresh(provider)

        stored = json.loads(provider._config_enc)
        assert stored["bot_token"].startswith("fernet:")
        assert stored["chat_id"] == "12345"

        parsed = json.loads(provider.config)
        assert parsed["bot_token"] == "tg-bot-token"
        assert parsed["chat_id"] == "12345"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_legacy_plaintext_config_reads_back(self, db_session):
        provider = NotificationProvider(
            name="Legacy telegram",
            provider_type="telegram",
            _config_enc=json.dumps({"bot_token": "legacy-bot-token", "chat_id": "42"}),
        )
        db_session.add(provider)
        await db_session.commit()
        await db_session.refresh(provider)

        assert json.loads(provider.config)["bot_token"] == "legacy-bot-token"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_read_api_masks_secrets_with_encrypted_storage(self, async_client, notification_provider_factory):
        provider = await notification_provider_factory(
            provider_type="telegram",
            config={"bot_token": "tg-bot-token", "chat_id": "12345"},
        )

        response = await async_client.get("/api/v1/notifications/")
        assert response.status_code == 200
        entry = next(p for p in response.json() if p["id"] == provider.id)
        assert entry["config"]["bot_token"] == SECRET_PLACEHOLDER
        assert entry["config"]["chat_id"] == "12345"


class TestSmartPlugSecrets:
    @pytest.mark.integration
    async def test_password_and_rest_headers_roundtrip(self, db_session):
        plug = SmartPlug(
            name="Encrypted plug",
            plug_type="rest",
            password="plug-password",
            rest_headers=json.dumps({"Authorization": "Bearer plug-header-token"}),
        )
        db_session.add(plug)
        await db_session.commit()
        await db_session.refresh(plug)

        assert plug._password_enc.startswith("fernet:")
        assert plug._rest_headers_enc.startswith("fernet:")
        assert plug.password == "plug-password"
        assert json.loads(plug.rest_headers)["Authorization"] == "Bearer plug-header-token"

    @pytest.mark.integration
    async def test_legacy_plaintext_reads_back(self, db_session):
        plug = SmartPlug(
            name="Legacy plug",
            plug_type="tasmota",
            _password_enc="legacy-plug-password",
            _rest_headers_enc=json.dumps({"Authorization": "Bearer legacy-header"}),
        )
        db_session.add(plug)
        await db_session.commit()
        await db_session.refresh(plug)

        assert plug.password == "legacy-plug-password"
        assert json.loads(plug.rest_headers)["Authorization"] == "Bearer legacy-header"


class TestVirtualPrinterAccessCode:
    @pytest.mark.integration
    async def test_roundtrip_and_legacy_passthrough(self, db_session):
        vp = VirtualPrinter(name="Encrypted VP", mode="archive", enabled=False)
        vp.access_code = PLAINTEXT_CODE
        db_session.add(vp)
        await db_session.commit()
        await db_session.refresh(vp)

        assert vp._access_code_enc.startswith("fernet:")
        assert vp.access_code == PLAINTEXT_CODE

        # The database.py startup backfill copies printers.access_code into
        # this column verbatim (as ciphertext); the property must decrypt it.
        vp._access_code_enc = encrypt_secret(PLAINTEXT_CODE)
        await db_session.commit()
        await db_session.refresh(vp)
        assert vp.access_code == PLAINTEXT_CODE


class TestSettingsTableSecrets:
    @pytest.mark.integration
    async def test_set_setting_encrypts_and_get_setting_decrypts(self, db_session):
        from backend.app.api.routes.settings import get_setting, set_setting

        await set_setting(db_session, "mqtt_password", "broker-password")
        await db_session.commit()

        raw = await _raw_setting(db_session, "mqtt_password")
        assert raw.startswith("fernet:")
        assert await get_setting(db_session, "mqtt_password") == "broker-password"

    @pytest.mark.integration
    async def test_legacy_plaintext_setting_reads_back(self, db_session):
        from backend.app.api.routes.settings import get_setting

        db_session.add(Settings(key="ha_token", value="legacy-ha-token"))
        await db_session.commit()
        assert await get_setting(db_session, "ha_token") == "legacy-ha-token"

    @pytest.mark.integration
    async def test_homeassistant_settings_decrypt_token(self, db_session):
        from backend.app.api.routes.settings import get_homeassistant_settings, set_setting

        await set_setting(db_session, "ha_enabled", "true")
        await set_setting(db_session, "ha_url", "http://ha.example.test")
        await set_setting(db_session, "ha_token", "ha-long-lived-token")
        await db_session.commit()

        result = await get_homeassistant_settings(db_session)
        assert result["ha_token"] == "ha-long-lived-token"
        assert (await _raw_setting(db_session, "ha_token")).startswith("fernet:")

    @pytest.mark.integration
    async def test_prometheus_settings_decrypt_token(self, db_session):
        from backend.app.api.routes.metrics import get_prometheus_settings
        from backend.app.api.routes.settings import set_setting

        await set_setting(db_session, "prometheus_enabled", "true")
        await set_setting(db_session, "prometheus_token", "scrape-token")
        await db_session.commit()

        enabled, token = await get_prometheus_settings(db_session)
        assert enabled is True
        assert token == "scrape-token"

    @pytest.mark.integration
    async def test_ldap_bind_password_decrypts_in_parsed_config(self, db_session):
        from backend.app.services.ldap_service import parse_ldap_config

        db_session.add(Settings(key="ldap_enabled", value="true"))
        db_session.add(Settings(key="ldap_server_url", value="ldap://ldap.example.test"))
        # Legacy plaintext row: parse_ldap_config must pass it through.
        db_session.add(Settings(key="ldap_bind_password", value="legacy-bind-password"))
        await db_session.commit()

        settings = {s.key: s.value for s in (await db_session.scalars(select(Settings))).all()}
        config = parse_ldap_config(settings)
        assert config is not None
        assert config.bind_password == "legacy-bind-password"

        # Encrypted row decrypts to the same value.
        await db_session.execute(
            Settings.__table__.update()
            .where(Settings.key == "ldap_bind_password")
            .values(value=encrypt_setting_value("ldap_bind_password", "bind-password"))
        )
        db_session.expire_all()
        settings = {s.key: s.value for s in (await db_session.scalars(select(Settings))).all()}
        assert parse_ldap_config(settings).bind_password == "bind-password"

    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_settings_read_api_masks_encrypted_secrets(self, async_client, db_session):
        from backend.app.api.routes.settings import set_setting

        await set_setting(db_session, "mqtt_password", "broker-password")
        await db_session.commit()

        response = await async_client.get("/api/v1/settings/")
        assert response.status_code == 200
        assert response.json()["mqtt_password"] == SECRET_PLACEHOLDER


class TestCloudGlobalFallbackToken:
    @pytest.mark.asyncio
    @pytest.mark.integration
    async def test_store_and_read_global_token(self, db_session):
        from backend.app.api.routes.cloud import get_stored_token, store_token

        await store_token(db_session, "bambu-global-token", "user@example.test", "global", None)

        raw = await _raw_setting(db_session, "bambu_cloud_token")
        assert raw.startswith("fernet:")
        token, email, region = await get_stored_token(db_session, None)
        assert token == "bambu-global-token"
        assert email == "user@example.test"
        assert region == "global"

    @pytest.mark.integration
    async def test_legacy_plaintext_global_token_reads_back(self, db_session):
        from backend.app.api.routes.cloud import get_stored_token

        db_session.add(Settings(key="bambu_cloud_token", value="legacy-global-token"))
        await db_session.commit()

        token, _email, _region = await get_stored_token(db_session, None)
        assert token == "legacy-global-token"


class TestFailClosedBehaviour:
    def test_new_secret_write_refused_without_key(self, monkeypatch, db_session):
        monkeypatch.setattr(enc_mod, "_load_or_generate_key", lambda: (None, "none"))
        enc_mod._fernet_instance = None

        from backend.app.models.printer import Printer

        printer = Printer(name="No key", serial_number="00M09NOKEY", ip_address="192.168.50.1")
        with pytest.raises(RuntimeError, match="refusing to store a new secret in plaintext"):
            printer.access_code = PLAINTEXT_CODE

    def test_plaintext_fallback_opt_in_stores_plaintext(self, monkeypatch, db_session):
        monkeypatch.setenv("MFA_ALLOW_PLAINTEXT_FALLBACK", "true")
        monkeypatch.setattr(enc_mod, "_load_or_generate_key", lambda: (None, "none"))
        enc_mod._fernet_instance = None

        from backend.app.models.printer import Printer

        printer = Printer(name="Fallback", serial_number="00M09FALLBK", ip_address="192.168.50.2")
        printer.access_code = PLAINTEXT_CODE
        assert printer._access_code_enc == PLAINTEXT_CODE
        assert printer.access_code == PLAINTEXT_CODE

    def test_undecryptable_setting_fails_closed(self, db_session):
        with pytest.raises(RuntimeError, match="different MFA_ENCRYPTION_KEY"):
            decrypt_setting_value("mqtt_password", _other_fernet_token("x"))


class TestBackupRestorePrecedent:
    """The Fernet key travels with the backup zip and is restored before the
    database swap (settings.py B1) — already covered for TOTP/OIDC by
    test_full_backup_roundtrip.py. The new fields ride the exact same
    mechanism, so an encrypted-credential backup restores onto another
    install with working credentials."""

    @pytest.mark.integration
    async def test_backup_zips_include_the_encryption_key_file(self, tmp_path, monkeypatch):
        import inspect

        from backend.app.services import full_backup_files

        source = inspect.getsource(full_backup_files)
        assert ".mfa_encryption_key" in source
        # The restore path re-installs the key before swapping the database.
        from backend.app.api.routes import settings as settings_routes

        assert "Restored .mfa_encryption_key from backup" in inspect.getsource(settings_routes)


@pytest.mark.integration
async def test_existing_credentials_are_encrypted_on_upgrade(db_session, printer_factory):
    from backend.app.core.credential_storage_migration import migrate_credentials_at_rest

    printer = await printer_factory(access_code=PLAINTEXT_CODE)
    printer._access_code_enc = PLAINTEXT_CODE
    legacy_user = User(username="legacy-cloud")
    legacy_user._orca_cloud_refresh_token_enc = "fixture-refresh-token"
    url = "https://test:test@example.test/path"
    provider = NotificationProvider(
        name="Legacy provider",
        provider_type="webhook",
        config=json.dumps({"endpoint": "https://example.test/"}),
    )
    provider._config_enc = json.dumps({"endpoint": url, "label": "fixture"})
    db_session.add_all([legacy_user, provider, Settings(key="mqtt_password", value="fixture-mqtt")])
    await db_session.flush()

    conn = await db_session.connection()
    await migrate_credentials_at_rest(conn)
    for record in (printer, legacy_user, provider):
        await db_session.refresh(record)
    assert printer._access_code_enc.startswith("fernet:")
    assert printer.access_code == PLAINTEXT_CODE
    assert (legacy_user._orca_cloud_refresh_token_enc or "").startswith("fernet:")
    assert legacy_user.orca_cloud_refresh_token == "fixture-refresh-token"
    assert json.loads(provider._config_enc)["endpoint"].startswith("fernet:")
    assert json.loads(provider.config) == {"endpoint": url, "label": "fixture"}
    stored = await _raw_setting(db_session, "mqtt_password")
    assert stored is not None and stored.startswith("fernet:")
    assert decrypt_secret(stored) == "fixture-mqtt"

    first_config = provider._config_enc
    await migrate_credentials_at_rest(conn)
    await db_session.refresh(provider)
    assert provider._config_enc == first_config
    assert await _raw_setting(db_session, "mqtt_password") == stored
