"""Discord cog that keeps scheduled events in sync with Google Calendars."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import datetime
from typing import TYPE_CHECKING, Any, Iterable, Optional, Sequence, cast

import discord
import pendulum
from discord.ext import commands, tasks

from maglab_events_bot.models.events import CalendarEvent, CancelledCalendarEvent
from maglab_events_bot.services.business_hours import build_business_hours_plan
from maglab_events_bot.services.business_profile import publish_business_hours
from maglab_events_bot.services.calendar import CalendarFetcher
from maglab_events_bot.services.discord_api import (
    apply_uid_marker,
    find_matching_discord_event,
    get_bot_guild,
    prune_orphaned_events,
)

if TYPE_CHECKING:
    from maglab_events_bot.bot import MagLabBot

logger = logging.getLogger(__name__)


class CalendarSyncCog(commands.Cog):
    """Synchronizes Discord scheduled events with Google Calendar feeds."""

    def __init__(self, bot: MagLabBot) -> None:
        self.bot = bot
        self.settings = bot.settings
        self.timezone = pendulum.timezone(self.settings.timezone)
        self.interval_hours = self.settings.calendar_sync_interval_hours
        self.allow_fragments = ("We are",)
        self.fetcher = CalendarFetcher()
        self._reconciliation_lock = bot.reconciliation_lock

    async def cog_load(self) -> None:
        if not self.sync_calendar_events.is_running():
            self.sync_calendar_events.change_interval(hours=self.interval_hours)
            self.sync_calendar_events.start()
            logger.info("Calendar sync loop started")

    async def cog_unload(self) -> None:
        if self.sync_calendar_events.is_running():
            self.sync_calendar_events.cancel()
            logger.info("Calendar sync loop stopped")

    async def _get_guild(self) -> Optional[discord.Guild]:
        return await get_bot_guild(self.bot, self.settings.guild_id)

    @tasks.loop(hours=1)
    async def sync_calendar_events(self) -> None:
        try:
            async with self._reconciliation_lock:
                await self._sync_calendar_events_once()
        except discord.HTTPException as exc:
            logger.warning(
                "calendar.sync_discord_api_failed",
                extra={
                    "guild_id": self.settings.guild_id,
                    "status": getattr(exc, "status", None),
                    "code": getattr(exc, "code", None),
                    "error": str(exc),
                },
            )
        except Exception:  # pylint: disable=broad-except
            logger.exception("calendar.sync_failed", extra={"guild_id": self.settings.guild_id})

    async def _sync_calendar_events_once(self) -> None:
        now_local = pendulum.now(self.timezone)
        business_sync_enabled = self.settings.business_hours_sync_enabled
        fetch_horizon_days = max(
            self.settings.sync_days,
            self.settings.business_hours_horizon_days if business_sync_enabled else 0,
        )
        all_events, all_cancellations = await self.fetcher.fetch_events(
            self.settings.get_ics_urls(),
            sync_horizon_days=fetch_horizon_days,
            timezone_name=self.settings.timezone,
            window_start=now_local.start_of("day") if business_sync_enabled else None,
            strict=True,
        )
        if business_sync_enabled:
            await self._sync_business_profile_hours(all_events, now_local=now_local)

        guild = await self._get_guild()
        if not guild:
            return

        discord_window_start = now_local.in_timezone("UTC")
        discord_window_end = discord_window_start.add(days=self.settings.sync_days)
        events = [
            event
            for event in all_events
            if event.end_time >= discord_window_start and event.start_time <= discord_window_end
        ]
        cancellations = [
            cancellation
            for cancellation in all_cancellations
            if cancellation.end_time >= discord_window_start
            and cancellation.start_time <= discord_window_end
        ]
        existing_events = await guild.fetch_scheduled_events()

        existing_events = await self._process_events(guild, existing_events, events)
        existing_events = await self._process_cancellations(guild, existing_events, cancellations)

        allowed_uids = {event.uid for event in events} | {event.instance_uid for event in events}
        calendar_keys = self._build_calendar_keys(events)
        await prune_orphaned_events(
            guild,
            calendar_keys,
            allowed_uids=allowed_uids,
            window_end=discord_window_end,
            timezone_name=self.settings.timezone,
            allow_fragments=self.allow_fragments,
            events=existing_events,
        )

        logger.info(
            "calendar.sync_completed",
            extra={
                "guild_id": self.settings.guild_id,
                "events": len(events),
                "cancellations": len(cancellations),
            },
        )

    async def _sync_business_profile_hours(
        self,
        events: Sequence[CalendarEvent],
        *,
        now_local: pendulum.DateTime,
    ) -> None:
        credentials = (
            self.settings.gb_profile_location,
            self.settings.gb_oauth_client_id,
            self.settings.gb_oauth_client_secret,
            self.settings.gb_oauth_refresh_token,
        )
        if not all(credentials):
            logger.error("business_hours.sync_credentials_missing")
            return

        first_date = now_local.date()
        last_date = now_local.add(days=self.settings.business_hours_horizon_days - 1).date()
        try:
            plan = build_business_hours_plan(
                events,
                timezone_name=self.settings.timezone,
                first_date=first_date,
                last_date=last_date,
            )
            changed = await asyncio.to_thread(
                publish_business_hours,
                plan,
                first_date=first_date,
                last_date=last_date,
                location=cast(str, self.settings.gb_profile_location),
                client_id=cast(str, self.settings.gb_oauth_client_id),
                client_secret=cast(str, self.settings.gb_oauth_client_secret),
                refresh_token=cast(str, self.settings.gb_oauth_refresh_token),
            )
        except Exception:  # pylint: disable=broad-except
            logger.exception(
                "business_hours.sync_failed",
                extra={"first_date": str(first_date), "last_date": str(last_date)},
            )
            return

        logger.info(
            "business_hours.sync_published" if changed else "business_hours.sync_unchanged",
            extra={"first_date": str(first_date), "last_date": str(last_date)},
        )

    @sync_calendar_events.before_loop
    async def before_sync(self) -> None:
        await self.bot.wait_until_ready()

    @sync_calendar_events.after_loop
    async def after_sync(self) -> None:
        logger.info("Calendar sync loop ended")

    async def _process_events(
        self,
        guild: discord.Guild,
        discord_events: Sequence[discord.ScheduledEvent],
        calendar_events: Iterable[CalendarEvent],
    ) -> list[discord.ScheduledEvent]:
        current_events = list(discord_events)
        calendar_events = list(calendar_events)
        uid_counts = Counter(event.uid for event in calendar_events)
        for calendar_event in calendar_events:
            start_time_display = calendar_event.start_time.in_timezone(
                self.timezone
            ).to_datetime_string()
            match = find_matching_discord_event(
                current_events, calendar_event, allow_reschedule=uid_counts[calendar_event.uid] == 1
            )
            desired_description = apply_uid_marker(
                calendar_event.description, calendar_event.instance_uid
            )
            if match:
                if self._event_matches_calendar(match, calendar_event, desired_description):
                    logger.debug(
                        "Skipping unchanged event '%s' scheduled at %s",
                        calendar_event.name,
                        start_time_display,
                    )
                    continue
                logger.info(
                    "Updating event '%s' scheduled at %s", calendar_event.name, start_time_display
                )
                changes: dict[str, Any] = {
                    "name": calendar_event.name,
                    "description": desired_description,
                    "end_time": calendar_event.end_time,
                    "location": calendar_event.location,
                }
                if not self._has_started(match):
                    changes["start_time"] = calendar_event.start_time
                try:
                    updated_event = await match.edit(**changes)
                    if updated_event is not match:
                        current_events = [
                            updated_event if event.id == match.id else event
                            for event in current_events
                        ]
                except Exception as exc:  # pylint: disable=broad-except
                    logger.exception("Failed updating event '%s': %s", calendar_event.name, exc)
            else:
                logger.info(
                    "Creating event '%s' scheduled at %s", calendar_event.name, start_time_display
                )
                try:
                    created_event = await guild.create_scheduled_event(
                        name=calendar_event.name,
                        description=desired_description,
                        start_time=calendar_event.start_time,
                        end_time=calendar_event.end_time,
                        entity_type=discord.EntityType.external,
                        location=calendar_event.location,
                        privacy_level=discord.PrivacyLevel.guild_only,
                    )
                    if created_event is not None:
                        current_events.append(created_event)
                except Exception as exc:  # pylint: disable=broad-except
                    logger.exception("Failed creating event '%s': %s", calendar_event.name, exc)
        return current_events

    async def _process_cancellations(
        self,
        guild: discord.Guild,
        discord_events: Sequence[discord.ScheduledEvent],
        cancellations: Iterable[CancelledCalendarEvent],
    ) -> list[discord.ScheduledEvent]:
        current_events = list(discord_events)
        for cancellation in cancellations:
            match = find_matching_discord_event(
                current_events, cancellation, allow_reschedule=False
            )
            if not match:
                continue
            start_time_display = cancellation.start_time.in_timezone(
                self.timezone
            ).to_datetime_string()
            logger.info(
                "Removing canceled event '%s' scheduled at %s",
                cancellation.name,
                start_time_display,
            )
            try:
                await match.delete()
                current_events = [event for event in current_events if event.id != match.id]
            except Exception as exc:  # pylint: disable=broad-except
                logger.exception("Failed deleting event '%s': %s", cancellation.name, exc)
        return current_events

    @staticmethod
    def _build_calendar_keys(
        events: Iterable[CalendarEvent],
    ) -> Iterable[tuple[str, pendulum.DateTime, str]]:
        for event in events:
            start = event.start_time.replace(second=0, microsecond=0)
            yield (event.name, start, event.location)

    @staticmethod
    def _to_utc_minute(value: datetime | None) -> Optional[pendulum.DateTime]:
        if value is None:
            return None
        return pendulum.instance(value).in_timezone("UTC").replace(second=0, microsecond=0)

    @staticmethod
    def _has_started(event: discord.ScheduledEvent) -> bool:
        """Discord rejects any edit that includes the start time once an event is running."""
        return event.status == discord.EventStatus.active

    @classmethod
    def _event_matches_calendar(
        cls,
        discord_event: discord.ScheduledEvent,
        calendar_event: CalendarEvent,
        desired_description: str,
    ) -> bool:
        start = cls._to_utc_minute(discord_event.start_time)
        end = cls._to_utc_minute(discord_event.end_time)
        return (
            (discord_event.name or "") == calendar_event.name
            and (discord_event.description or "") == desired_description
            and (
                cls._has_started(discord_event)
                or start == calendar_event.start_time.replace(second=0, microsecond=0)
            )
            and end == calendar_event.end_time.replace(second=0, microsecond=0)
            and (discord_event.location or "MAG Laboratory").strip() == calendar_event.location
        )
