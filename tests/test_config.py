import pytest
from pydantic import ValidationError

import maglab_events_bot.config as config_module
from maglab_events_bot.config import get_settings


@pytest.fixture(autouse=True)
def _config_fixture(monkeypatch):
    get_settings.cache_clear()
    model_config = dict(config_module.Settings.model_config)
    model_config["env_file"] = None
    monkeypatch.setattr(config_module.Settings, "model_config", model_config, raising=False)
    yield
    get_settings.cache_clear()


def test_get_settings_reads_environment(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "dummy-token")
    settings = get_settings()
    assert settings.discord_token == "dummy-token"


def test_get_settings_supports_csv_ics(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "dummy-token")
    monkeypatch.setenv(
        "ICS_URLS",
        "https://example.com/one.ics, https://example.com/two.ics",
    )
    settings = get_settings()
    assert settings.get_ics_urls() == [
        "https://example.com/one.ics",
        "https://example.com/two.ics",
    ]


def test_status_channel_is_optional_and_reads_ids(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "dummy-token")
    settings = get_settings()
    assert settings.status_channel_id is None
    assert settings.status_message_id is None
    assert settings.status_channel_rename is True

    get_settings.cache_clear()
    monkeypatch.setenv("STATUS_CHANNEL_ID", "123")
    monkeypatch.setenv("STATUS_MESSAGE_ID", "456")
    monkeypatch.setenv("STATUS_CHANNEL_RENAME", "false")
    settings = get_settings()
    assert settings.status_channel_id == 123
    assert settings.status_message_id == 456
    assert settings.status_channel_rename is False


def test_business_hours_sync_defaults_are_safe(monkeypatch):
    monkeypatch.setenv("DISCORD_TOKEN", "dummy-token")
    settings = get_settings()

    assert settings.business_hours_sync_enabled is False
    assert settings.business_hours_horizon_days == 60


def test_missing_token_raises_validation_error(monkeypatch):
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    with pytest.raises(ValidationError):
        get_settings()


def test_configuration_errors_do_not_reveal_other_settings(monkeypatch):
    monkeypatch.delenv("DISCORD_TOKEN", raising=False)
    monkeypatch.setenv("GB_OAUTH_REFRESH_TOKEN", "refresh-secret")

    with pytest.raises(ValidationError) as error:
        get_settings()

    assert "DISCORD_TOKEN" in str(error.value)
    assert "secret" not in str(error.value)
