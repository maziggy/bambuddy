"""Home Assistant provider as an action, not just a notification (#2778).

Action mode sends the Data object as the whole service-call body, so services
that aren't notify-shaped (light.turn_off, script.turn_on, ...) pass HA's
schema check. Template variables fill {placeholders} in the Data field's
string values in both modes.
"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.app.services.notification_service import NotificationService


def _client_returning(status_code=200):
    mock_response = MagicMock()
    mock_response.status_code = status_code
    mock_response.text = ""
    mock_client = AsyncMock()
    mock_client.post = AsyncMock(return_value=mock_response)
    return mock_client


def _provider(config: dict, attach_photo: bool = False):
    provider = MagicMock()
    provider.provider_type = "homeassistant"
    provider.config = json.dumps(config)
    provider.quiet_hours_enabled = False
    provider.attach_photo = attach_photo
    provider.photo_skip_events = None
    return provider


@pytest.fixture
def service():
    return NotificationService()


@pytest.fixture
def ha_settings():
    with patch(
        "backend.app.api.routes.settings.get_homeassistant_settings",
        new_callable=AsyncMock,
        return_value={"ha_url": "http://ha.local:8123", "ha_token": "tok", "ha_enabled": True},
    ):
        yield


class TestActionMode:
    @pytest.mark.asyncio
    async def test_action_sends_data_object_as_whole_body(self, service, ha_settings):
        mock_client = _client_returning()
        config = {"mode": "action", "service": "light.turn_off", "data": '{"entity_id": "light.printer_room"}'}

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            success, message = await service._send_homeassistant(
                config, "Print done", "Benchy finished", db=AsyncMock()
            )

        assert success is True
        assert message == "Action sent to Home Assistant"
        call = mock_client.post.call_args
        assert call.args[0] == "http://ha.local:8123/api/services/light/turn_off"
        assert call.kwargs["json"] == {"entity_id": "light.printer_room"}

    @pytest.mark.asyncio
    async def test_action_never_gets_photo(self, service, ha_settings):
        mock_client = _client_returning()
        config = {"mode": "action", "service": "script.turn_on", "data": '{"entity_id": "script.after_print"}'}

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            await service._send_homeassistant(config, "T", "B", db=AsyncMock(), image_url="https://x.example/p.jpg")

        assert mock_client.post.call_args.kwargs["json"] == {"entity_id": "script.after_print"}

    @pytest.mark.asyncio
    async def test_action_without_data_sends_empty_body(self, service, ha_settings):
        mock_client = _client_returning()

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            success, _ = await service._send_homeassistant(
                {"mode": "action", "service": "script.after_print"}, "T", "B", db=AsyncMock()
            )

        assert success is True
        assert mock_client.post.call_args.args[0] == "http://ha.local:8123/api/services/script/after_print"
        assert mock_client.post.call_args.kwargs["json"] == {}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("service_value", [None, "", "   "])
    async def test_action_without_service_refused(self, service, ha_settings, service_value):
        """No service would fall back to persistent_notification.create."""
        mock_client = _client_returning()
        config = {"mode": "action", "data": '{"entity_id": "light.x"}'}
        if service_value is not None:
            config["service"] = service_value

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            success, message = await service._send_homeassistant(config, "T", "B", db=AsyncMock())

        assert success is False
        assert "Action mode needs a Home Assistant service" in message
        mock_client.post.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", [None, "", "notification"])
    async def test_notification_mode_unchanged(self, service, ha_settings, mode):
        mock_client = _client_returning()
        config = {"service": "notify.mobile_app_x", "data": '{"ttl": 0}'}
        if mode is not None:
            config["mode"] = mode

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            success, message = await service._send_homeassistant(
                config, "T", "B", db=AsyncMock(), image_url="https://x.example/p.jpg"
            )

        assert success is True
        assert message == "Notification sent via Home Assistant"
        assert mock_client.post.call_args.kwargs["json"] == {
            "title": "T",
            "message": "B",
            "data": {"ttl": 0, "image": "https://x.example/p.jpg"},
        }


class TestDataVariables:
    @pytest.mark.asyncio
    async def test_variables_fill_string_values_only(self, service, ha_settings):
        mock_client = _client_returning()
        data = {
            "entity_id": "script.after_print",
            "variables": {"printer": "{printer}", "file": "Job {filename} on {printer}", "layers": 120},
            "tags": ["{printer}", 3, True, None],
            "keep": "{not_a_variable}",
        }
        config = {"mode": "action", "service": "script.turn_on", "data": json.dumps(data)}
        variables = {"printer": 'X1C "Lab" \\ 1', "filename": "benchy.3mf", "eta": None}

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            await service._send_homeassistant(config, "T", "B", db=AsyncMock(), variables=variables)

        assert mock_client.post.call_args.kwargs["json"] == {
            "entity_id": "script.after_print",
            "variables": {
                "printer": 'X1C "Lab" \\ 1',
                "file": 'Job benchy.3mf on X1C "Lab" \\ 1',
                "layers": 120,
            },
            "tags": ['X1C "Lab" \\ 1', 3, True, None],
            "keep": "{not_a_variable}",
        }

    @pytest.mark.asyncio
    async def test_none_variable_fills_empty(self, service, ha_settings):
        mock_client = _client_returning()
        config = {"mode": "action", "service": "script.turn_on", "data": '{"eta": "{eta}"}'}

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            await service._send_homeassistant(config, "T", "B", db=AsyncMock(), variables={"eta": None})

        assert mock_client.post.call_args.kwargs["json"] == {"eta": ""}

    @pytest.mark.asyncio
    async def test_notification_mode_data_filled_too(self, service, ha_settings):
        mock_client = _client_returning()
        config = {"service": "notify.mobile_app_x", "data": '{"group": "{printer}"}'}

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            await service._send_homeassistant(config, "T", "B", db=AsyncMock(), variables={"printer": "P1S"})

        assert mock_client.post.call_args.kwargs["json"]["data"] == {"group": "P1S"}

    @pytest.mark.asyncio
    async def test_event_send_passes_variables_through(self, service, ha_settings):
        """_send_to_provider hands the event's variables to the HA sender."""
        mock_client = _client_returning()
        provider = _provider(
            {"mode": "action", "service": "script.turn_on", "data": '{"entity_id": "script.x", "who": "{printer}"}'}
        )

        with patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client):
            success, _ = await service._send_to_provider(
                provider,
                "Title",
                "Body",
                db=AsyncMock(),
                event_type="print_complete",
                variables={"printer": "H2D"},
            )

        assert success is True
        assert mock_client.post.call_args.kwargs["json"] == {"entity_id": "script.x", "who": "H2D"}


def _digest_provider(config: dict, provider_type: str = "homeassistant"):
    provider = MagicMock()
    provider.id = 1
    provider.name = "HA"
    provider.provider_type = provider_type
    provider.enabled = True
    provider.daily_digest_enabled = True
    provider.daily_digest_time = "07:00"
    provider.config = json.dumps(config)
    return provider


class TestNoDigestNoPhotoForActions:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("config", "queued"),
        [
            ({"mode": "action", "service": "light.turn_off"}, False),
            ({"mode": "notification", "service": "notify.mobile_app_x"}, True),
            ({}, True),
        ],
    )
    async def test_action_is_never_queued_for_the_digest(self, service, config, queued):
        provider = _digest_provider(config)

        with (
            patch.object(service, "_send_to_provider", new_callable=AsyncMock, return_value=(True, None)) as send,
            patch.object(service, "_queue_for_digest", new_callable=AsyncMock) as queue,
            patch.object(service, "_update_provider_status", new_callable=AsyncMock),
            patch.object(service, "_log_notification", new_callable=AsyncMock),
        ):
            await service._send_to_providers(
                providers=[provider], title="T", message="B", db=AsyncMock(), event_type="print_complete"
            )

        send.assert_called_once()
        assert queue.called is queued

    @pytest.mark.asyncio
    async def test_action_builds_no_photo(self, service, ha_settings):
        mock_client = _client_returning()
        provider = _provider({"mode": "action", "service": "light.turn_off"}, attach_photo=True)

        with (
            patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client),
            patch.object(service, "_get_or_build_photo_url", new_callable=AsyncMock, return_value="u") as build,
        ):
            await service._send_to_provider(
                provider, "T", "B", db=AsyncMock(), image_data=b"jpeg", event_type="print_complete"
            )

        build.assert_not_called()
        assert mock_client.post.call_args.kwargs["json"] == {}

    @pytest.mark.asyncio
    async def test_notification_mode_still_builds_photo(self, service, ha_settings):
        mock_client = _client_returning()
        provider = _provider({"service": "notify.mobile_app_x"}, attach_photo=True)

        with (
            patch.object(service, "_get_client", new_callable=AsyncMock, return_value=mock_client),
            patch.object(service, "_get_or_build_photo_url", new_callable=AsyncMock, return_value="u") as build,
        ):
            await service._send_to_provider(
                provider, "T", "B", db=AsyncMock(), image_data=b"jpeg", event_type="print_complete"
            )

        build.assert_called_once()

    @pytest.mark.parametrize(
        ("provider_type", "config", "expected"),
        [
            ("homeassistant", '{"mode": "action"}', True),
            ("homeassistant", {"mode": " action "}, True),
            ("homeassistant", '{"mode": "notification"}', False),
            ("homeassistant", "not json", False),
            ("homeassistant", "[]", False),
            ("webhook", '{"mode": "action"}', False),
        ],
    )
    def test_is_ha_action(self, provider_type, config, expected):
        from backend.app.services.notification_service import _is_ha_action

        provider = MagicMock()
        provider.provider_type = provider_type
        provider.config = config
        assert _is_ha_action(provider) is expected
