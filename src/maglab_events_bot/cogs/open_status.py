"""Discord cog that manages the open-status scheduled event."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

import aiohttp
import discord
import pendulum
from discord.ext import commands, tasks

from maglab_events_bot.services.discord_api import (
    delete_open_status_events,
    enforce_single_synoptic_image,
    ensure_open_status_event,
    fetch_relevant_events,
    get_bot_guild,
    has_active_non_fragment_event,
)
from maglab_events_bot.services.grafana import (
    fetch_grafana_sensor_samples,
    get_grafana_open_status,
)
from maglab_events_bot.services.hal import fetch_hal_status
from maglab_events_bot.services.status_channel import StatusChannelReconciler
from maglab_events_bot.services.synoptic import (
    MOTION_SENSORS,
    SYNOPTIC_FIELDS,
    privacy_switch_state,
    synoptic_image_state_key,
)
from maglab_events_bot.tasks.synoptic import get_synoptic_image_bytes_async
from maglab_events_bot.utils.formatting import format_hal_sensor_table
from maglab_events_bot.utils.http import build_aiohttp_client

if TYPE_CHECKING:
    from maglab_events_bot.bot import MagLabBot

logger = logging.getLogger(__name__)


class OpenStatusCog(commands.Cog):
    """Keeps the "We are OPEN" event up-to-date from Grafana's live switch."""

    def __init__(self, bot: MagLabBot) -> None:
        self.bot = bot
        self.settings = bot.settings
        self.timezone = pendulum.timezone(self.settings.timezone)
        self.interval_minutes = self.settings.open_status_interval_minutes
        self.we_are_fragment = "We are"
        self._http_client: Optional[aiohttp.ClientSession] = None
        self._synoptic_cache = bot.synoptic_cache
        self._reconciliation_lock = bot.reconciliation_lock
        self._status_channel = StatusChannelReconciler(
            bot,
            channel_id=self.settings.status_channel_id,
            message_id=self.settings.status_message_id,
            rename_channel=self.settings.status_channel_rename,
            hal_url=str(self.settings.hal_url),
        )

    async def cog_load(self) -> None:
        if self._http_client is None:
            self._http_client = await build_aiohttp_client()
        if not self.poll_hal_status.is_running():
            self.poll_hal_status.change_interval(minutes=self.interval_minutes)
            self.poll_hal_status.start()
            logger.info("Open status poll loop started")

    async def cog_unload(self) -> None:
        if self.poll_hal_status.is_running():
            self.poll_hal_status.cancel()
            logger.info("Open status poll loop stopped")
        if self._http_client:
            await self._http_client.close()

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.channel_id == self.settings.status_channel_id:
            self._status_channel.invalidate_message(payload.message_id)

    @property
    def _bot_user_id(self) -> Optional[int]:
        return self.bot.user.id if self.bot.user else None

    async def _get_guild(self) -> Optional[discord.Guild]:
        return await get_bot_guild(self.bot, self.settings.guild_id)

    @tasks.loop(minutes=1)
    async def poll_hal_status(self) -> None:
        try:
            async with self._reconciliation_lock:
                await self._poll_hal_status_once()
        except discord.HTTPException as exc:
            logger.warning(
                "hal.poll_discord_api_failed",
                extra={
                    "guild_id": self.settings.guild_id,
                    "status": getattr(exc, "status", None),
                    "code": getattr(exc, "code", None),
                    "error": str(exc),
                },
            )
        except Exception:  # pylint: disable=broad-except
            # An escaping error would stop the loop and freeze the last published status.
            logger.exception("hal.poll_failed", extra={"guild_id": self.settings.guild_id})

    async def _poll_hal_status_once(self) -> None:
        guild = await self._get_guild()
        if not guild:
            return

        discord_events = await fetch_relevant_events(guild)

        if self._http_client is None:
            self._http_client = await build_aiohttp_client()

        grafana_samples = await fetch_grafana_sensor_samples(
            **self.settings.grafana_request_options(),
            fields=SYNOPTIC_FIELDS,
            session=self._http_client,
            last_active_fields=tuple(MOTION_SENSORS),
        )
        grafana_is_open = get_grafana_open_status(
            grafana_samples,
            self.settings.grafana_open_switch_field,
            self.settings.grafana_max_sample_age_minutes,
        )
        privacy_state = privacy_switch_state(grafana_samples or {})
        if privacy_state is True:
            grafana_is_open = False
        elif privacy_state is None:
            if grafana_samples:
                logger.warning("grafana.privacy_switch_unknown")
            if grafana_is_open:
                grafana_is_open = None
        calendar_forces_space_open = await has_active_non_fragment_event(
            guild,
            fragment=self.we_are_fragment,
            events=discord_events,
        )
        calendar_forces_space_open = calendar_forces_space_open and privacy_state is False
        image_bytes = await get_synoptic_image_bytes_async(
            grafana_samples or {},
            space_is_open_override=True if calendar_forces_space_open else None,
            serve_cached_on_failure=False,
        )
        image_state_key = synoptic_image_state_key(
            grafana_samples or {},
            space_is_open_override=True if calendar_forces_space_open else None,
        )
        await self._status_channel.reconcile(
            guild,
            grafana_samples or {},
            image_bytes,
            image_state_key,
            space_is_open_override=True if calendar_forces_space_open else None,
        )

        discord_events = await self._reconcile_open_event(
            guild, discord_events, grafana_is_open, calendar_forces_space_open
        )
        await enforce_single_synoptic_image(
            guild,
            image_bytes,
            self.settings.timezone,
            cache=self._synoptic_cache,
            events=discord_events,
            image_state_key=image_state_key,
        )

    async def _reconcile_open_event(
        self,
        guild: discord.Guild,
        discord_events: list[discord.ScheduledEvent],
        grafana_is_open: bool | None,
        calendar_forces_space_open: bool,
    ) -> list[discord.ScheduledEvent]:
        if grafana_is_open is None:
            logger.warning(
                "grafana.open_switch_unavailable",
                extra={"guild_id": self.settings.guild_id},
            )
            return discord_events

        if not grafana_is_open:
            discord_events = await delete_open_status_events(
                guild,
                self.we_are_fragment,
                bot_user_id=self._bot_user_id,
                events=discord_events,
            )
            logger.info(
                "grafana.status_closed",
                extra={"guild_id": self.settings.guild_id},
            )
            return discord_events

        hal_status = await fetch_hal_status(
            str(self.settings.hal_url),
            self.timezone,
            session=self._http_client,
        )
        if hal_status is None:
            logger.warning(
                "hal.sensor_data_unavailable",
                extra={"guild_id": self.settings.guild_id},
            )
            return discord_events

        hal_status.status_text = "We are OPEN"

        if not hal_status.sensors:
            logger.warning(
                "hal.sensor_data_missing",
                extra={"guild_id": self.settings.guild_id},
            )
            return discord_events

        if calendar_forces_space_open:
            discord_events = await delete_open_status_events(
                guild,
                self.we_are_fragment,
                bot_user_id=self._bot_user_id,
                events=discord_events,
            )
            logger.info(
                "hal.skipped_due_to_active_event",
                extra={"guild_id": self.settings.guild_id},
            )
            return discord_events

        scraped_display = hal_status.scraped_at.to_datetime_string()
        formatted_message = format_hal_sensor_table(
            hal_status.status_text,
            hal_status.sensors,
            scraped_display,
            str(self.settings.hal_url),
        )
        discord_events = await ensure_open_status_event(
            guild,
            status_text=hal_status.status_text,
            description=formatted_message,
            timezone_name=self.settings.timezone,
            bot_user_id=self._bot_user_id,
            events=discord_events,
        )
        logger.info(
            "grafana.status_open",
            extra={
                "guild_id": self.settings.guild_id,
                "sensor_count": len(hal_status.sensors),
            },
        )

        return discord_events

    @poll_hal_status.before_loop
    async def before_poll_hal_status(self) -> None:
        await self.bot.wait_until_ready()

    @poll_hal_status.after_loop
    async def after_poll_hal_status(self) -> None:
        logger.info("Open status poll loop ended")
