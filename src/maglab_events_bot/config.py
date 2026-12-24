"""Application settings management."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, List, Union

from pydantic import AnyHttpUrl, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Central application configuration loaded from environment variables."""

    discord_token: str = Field(..., alias="DISCORD_TOKEN")
    guild_id: int = Field(697971426799517774, alias="GUILD_ID")
    status_channel_id: Union[int, None] = Field(None, alias="STATUS_CHANNEL_ID")
    status_message_id: Union[int, None] = Field(None, alias="STATUS_MESSAGE_ID")
    status_channel_rename: bool = Field(True, alias="STATUS_CHANNEL_RENAME")

    hal_url: AnyHttpUrl = Field(
        "https://www.maglaboratory.org/hal",
        alias="HAL_STATUS_URL",
    )
    open_status_interval_minutes: int = Field(5, ge=1, alias="OPEN_STATUS_INTERVAL_MINUTES")

    grafana_base_url: AnyHttpUrl = Field(
        "https://jane.maglab",
        alias="GRAFANA_BASE_URL",
    )
    grafana_datasource_id: int = Field(1, ge=1, alias="GRAFANA_DATASOURCE_ID")
    grafana_database: str = Field("maglab", alias="GRAFANA_DATABASE")
    grafana_measurement: str = Field("maglab", alias="GRAFANA_MEASUREMENT")
    grafana_open_switch_field: str = Field(
        "Open Switch",
        alias="GRAFANA_OPEN_SWITCH_FIELD",
    )
    grafana_max_sample_age_minutes: int = Field(
        15,
        ge=1,
        alias="GRAFANA_MAX_SAMPLE_AGE_MINUTES",
    )
    grafana_username: Union[str, None] = Field(None, alias="GRAFANA_USERNAME")
    grafana_password: Union[str, None] = Field(None, alias="GRAFANA_PASSWORD")
    grafana_verify_ssl: bool = Field(True, alias="GRAFANA_VERIFY_SSL")

    ics_urls: Union[List[AnyHttpUrl], str] = Field(
        default_factory=lambda: [
            "https://calendar.google.com/calendar/ical/c_3keov3j3lc5qscq754mb4n38b4%40group.calendar.google.com/public/basic.ics",
            "https://calendar.google.com/calendar/ical/bjpkvaeg1rjq9u3c6utecq1jos%40group.calendar.google.com/public/basic.ics",
        ],
        alias="ICS_URLS",
    )
    sync_days: int = Field(7, ge=1, alias="SYNC_DAYS")
    calendar_sync_interval_hours: int = Field(1, ge=1, alias="CALENDAR_SYNC_INTERVAL_HOURS")

    gb_profile_location: Union[str, None] = Field(None, alias="GB_PROFILE_LOCATION")
    gb_oauth_client_id: Union[str, None] = Field(None, alias="GB_OAUTH_CLIENT_ID")
    gb_oauth_client_secret: Union[str, None] = Field(None, alias="GB_OAUTH_CLIENT_SECRET")
    gb_oauth_refresh_token: Union[str, None] = Field(None, alias="GB_OAUTH_REFRESH_TOKEN")
    business_hours_sync_enabled: bool = Field(False, alias="BUSINESS_HOURS_SYNC_ENABLED")
    business_hours_horizon_days: int = Field(
        60,
        ge=14,
        le=365,
        alias="BUSINESS_HOURS_HORIZON_DAYS",
    )

    timezone: str = Field("America/Los_Angeles", alias="TIMEZONE")

    synoptic_output_path: Path = Field(
        Path(__file__).resolve().parent / "data/static/maglab_synoptic_view_scaled.png",
        alias="SYNOPTIC_OUTPUT_PATH",
    )
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
        hide_input_in_errors=True,  # validation errors would otherwise print other secrets
    )

    def grafana_request_options(self) -> dict[str, Any]:
        """Connection options shared by all Grafana requests."""
        return {
            "base_url": str(self.grafana_base_url),
            "datasource_id": self.grafana_datasource_id,
            "database": self.grafana_database,
            "measurement": self.grafana_measurement,
            "username": self.grafana_username,
            "password": self.grafana_password,
            "verify_tls": self.grafana_verify_ssl,
        }

    def get_ics_urls(self) -> List[str]:
        if isinstance(self.ics_urls, str):
            return [s.strip() for s in self.ics_urls.split(",") if s.strip()]
        return [str(url) for url in self.ics_urls]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
