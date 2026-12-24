"""Google Calendar ICS ingestion and normalization services."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable, List, Optional, Protocol, Tuple, runtime_checkable

import pendulum
import requests
from dateutil.rrule import rrulestr
from icalendar import Calendar
from pendulum.tz.timezone import FixedTimezone, Timezone

from maglab_events_bot.models.events import (
    CalendarEvent,
    CancelledCalendarEvent,
)
from maglab_events_bot.utils.formatting import truncate_description
from maglab_events_bot.utils.http import build_session

logger = logging.getLogger(__name__)


@runtime_checkable
class _SupportsTotalSeconds(Protocol):
    def total_seconds(self) -> float:
        """Return total seconds for duration-like values."""
        raise NotImplementedError


class CalendarFetcher:
    """Fetch and normalize ICS feed events from Google Calendars."""

    def __init__(self, session: Optional[requests.Session] = None) -> None:
        self.session = session or build_session()

    async def fetch_events(
        self,
        urls: Iterable[str],
        *,
        sync_horizon_days: int,
        timezone_name: str,
        window_start: Optional[pendulum.DateTime] = None,
        strict: bool = False,
    ) -> Tuple[List[CalendarEvent], List[CancelledCalendarEvent]]:
        events: List[CalendarEvent] = []
        cancellations: List[CancelledCalendarEvent] = []

        now_utc = window_start.in_timezone("UTC") if window_start else pendulum.now("UTC")
        future_window = now_utc.add(days=sync_horizon_days)
        tz = pendulum.timezone(timezone_name)

        summary = {"created": 0, "canceled": 0}

        urls = list(urls)
        if strict and not urls:
            raise ValueError("At least one calendar feed is required for reconciliation")
        for url in urls:
            try:
                feed_events, feed_cancellations = await self._fetch_single_calendar(
                    url,
                    now_utc,
                    future_window,
                    tz,
                )
                events.extend(feed_events)
                cancellations.extend(feed_cancellations)
                summary["created"] += len(feed_events)
                summary["canceled"] += len(feed_cancellations)
            except requests.RequestException as exc:
                logger.warning("calendar.fetch_error", extra={"url": url, "error": str(exc)})
                if strict:
                    raise
            except Exception:  # pylint: disable=broad-except
                logger.exception("calendar.ingest_failure", extra={"url": url})
                if strict:
                    raise
        logger.info(
            "calendar.sync_summary",
            extra={
                "total_events": len(events),
                "total_cancellations": len(cancellations),
                "per_feed": summary,
            },
        )
        return events, cancellations

    async def _fetch_single_calendar(
        self,
        url: str,
        window_start: pendulum.DateTime,
        window_end: pendulum.DateTime,
        tz: Timezone,
    ) -> Tuple[List[CalendarEvent], List[CancelledCalendarEvent]]:
        events: List[CalendarEvent] = []
        cancellations: List[CancelledCalendarEvent] = []

        loop = asyncio.get_running_loop()
        response = await loop.run_in_executor(None, self.session.get, url)
        response.raise_for_status()
        calendar = Calendar.from_ical(response.content)

        overrides: dict[str, dict[pendulum.DateTime, Any]] = {}
        excluded: dict[str, set[pendulum.DateTime]] = {}
        components = calendar.walk("VEVENT")
        for component in components:
            if component.errors:
                raise ValueError(f"Malformed calendar event: {component.errors}")
            uid = str(component.get("uid"))
            recurrence_id = component.get("recurrence-id")
            if recurrence_id:
                occurrence_id = self._normalize_date(recurrence_id.dt, tz).in_timezone("UTC")
                overrides.setdefault(uid, {})[occurrence_id] = component
            for value in self._date_values(component, "exdate"):
                excluded.setdefault(uid, set()).add(
                    self._normalize_date(value, tz).in_timezone("UTC")
                )

        for component in components:
            if component.get("recurrence-id"):
                continue
            uid = str(component.get("uid"))
            start, end = self._extract_start_end(component, tz)
            end_adjusted = end <= start
            duration = pendulum.duration(minutes=1) if end_adjusted else end - start
            rrule_field = component.get("rrule")
            rdates = self._date_values(component, "rdate")
            recurring = bool(rrule_field or rdates)
            weekly_pattern = False
            starts = {start}
            if rrule_field:
                # Expand in DTSTART's own zone so UTC-anchored rules keep fixed instants across DST.
                anchor = self._recurrence_anchor(component, start)
                rule_text = self._adjust_rrule_for_utc(rrule_field.to_ical().decode(), anchor)
                parts = dict(part.split("=", 1) for part in rule_text.upper().split(";"))
                if int(parts.get("INTERVAL", "1")) < 1:
                    raise ValueError("Recurrence interval must be positive")
                weekly_pattern = (
                    parts.get("FREQ") in {"DAILY", "WEEKLY"}
                    and parts.get("INTERVAL", "1") == "1"
                    and "COUNT" not in parts
                    and "UNTIL" not in parts
                )
                # Include occurrences that began before the window but still overlap it.
                rule = rrulestr(rule_text, dtstart=anchor)
                anchor_tz = anchor.timezone or tz
                starts = {
                    pendulum.instance(value).in_timezone(tz)
                    for value in rule.between(
                        window_start.in_timezone(anchor_tz) - duration,
                        window_end.in_timezone(anchor_tz),
                        inc=True,
                    )
                }
            starts.update(self._normalize_date(value, tz) for value in rdates)
            # A moved occurrence may overlap the window even if its original start doesn't.
            if recurring:
                starts.update(overrides.get(uid, {}))
            for occurrence_start in sorted(starts):
                occurrence_id = occurrence_start.in_timezone("UTC")
                override = overrides.get(uid, {}).get(occurrence_id)
                cancelled = (
                    str(component.get("status", "")).upper() == "CANCELLED"
                    or (
                        override is not None
                        and str(override.get("status", "")).upper() == "CANCELLED"
                    )
                    or (override is None and occurrence_id in excluded.get(uid, set()))
                )
                occurrence_end = occurrence_start + duration
                if override is not None:
                    if override.get("dtstart"):
                        occurrence_start = self._normalize_date(override["dtstart"].dt, tz)
                    occurrence_end = (
                        self._normalize_date(override["dtend"].dt, tz)
                        if override.get("dtend")
                        else occurrence_start + duration
                    )
                if not self._within_window(
                    occurrence_start, occurrence_end, window_start, window_end
                ):
                    continue
                if end_adjusted:
                    logger.warning(
                        "calendar.event_end_adjusted",
                        extra={"uid": uid, "start": occurrence_start.isoformat()},
                    )
                    end_adjusted = False  # once per series is enough
                values: dict[str, Any] = {
                    "uid": uid,
                    "name": self._event_text(
                        component, override, "summary", "Untitled Event", cancelled
                    ),
                    "description": truncate_description(
                        self._event_text(component, override, "description", "", cancelled)
                    ),
                    "location": self._event_text(
                        component, override, "location", "MAG Laboratory", cancelled
                    )
                    or "MAG Laboratory",
                    "start_time": occurrence_start.in_timezone("UTC"),
                    "end_time": occurrence_end.in_timezone("UTC"),
                    "recurrence_start": occurrence_id if recurring else None,
                }
                if cancelled:
                    cancellations.append(CancelledCalendarEvent(**values))
                else:
                    events.append(
                        CalendarEvent(
                            **values,
                            recurring=recurring,
                            weekly_pattern=weekly_pattern and override is None,
                        )
                    )
        return events, cancellations

    @staticmethod
    def _date_values(component, key: str) -> list[Any]:
        fields = component.get(key, [])
        if not isinstance(fields, list):
            fields = [fields]
        return [value.dt for field in fields for value in getattr(field, "dts", [])]

    @staticmethod
    def _recurrence_anchor(component, start: pendulum.DateTime) -> pendulum.DateTime:
        value = component.get("dtstart").dt
        if getattr(value, "tzinfo", None) is None:
            return start
        return start.in_timezone(pendulum.instance(value).timezone)

    @staticmethod
    def _event_text(component, override, key: str, default: str, cancelled: bool) -> str:
        base = str(component.get(key, default)).strip()
        value = base if override is None else str(override.get(key, base)).strip()
        return (value or base) if cancelled else value

    @staticmethod
    def _normalize_date(
        value,
        default_tz: Timezone | FixedTimezone | None = None,
    ) -> pendulum.DateTime:
        """Normalize ical date/date-time values into timezone-aware pendulum DateTime."""
        tz = default_tz or pendulum.timezone("UTC")

        if isinstance(value, pendulum.DateTime):
            return value.in_timezone(tz)

        if isinstance(value, pendulum.Date):
            return pendulum.datetime(value.year, value.month, value.day, tz=tz)

        if hasattr(value, "tzinfo"):
            return pendulum.instance(value, tz=tz).in_timezone(tz)

        if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
            return pendulum.datetime(value.year, value.month, value.day, tz=tz)

        return pendulum.instance(value, tz=tz)

    @staticmethod
    def _extract_start_end(component, tz: Timezone) -> Tuple[pendulum.DateTime, pendulum.DateTime]:
        dtstart = component.get("dtstart")
        if not dtstart:
            raise ValueError("VEVENT is missing DTSTART")
        start = CalendarFetcher._normalize_date(dtstart.dt, tz)

        dtend_field = component.get("dtend")
        duration_field = component.get("duration")
        end: Optional[pendulum.DateTime] = None

        if dtend_field:
            end = CalendarFetcher._normalize_date(dtend_field.dt, tz)
        elif duration_field:
            duration_value = duration_field.dt
            seconds: Optional[float] = None
            if isinstance(duration_value, _SupportsTotalSeconds):
                seconds = float(duration_value.total_seconds())
            elif isinstance(duration_value, (int, float)):
                seconds = float(duration_value)
            if seconds is not None:
                end = start + pendulum.duration(seconds=seconds)

        if end is None:
            end = start.add(hours=1)

        return start, end

    @staticmethod
    def _adjust_rrule_for_utc(rrule_str: str, start: pendulum.DateTime) -> str:
        if "UNTIL" not in rrule_str:
            return rrule_str

        parts = rrule_str.split(";")
        for idx, part in enumerate(parts):
            if part.startswith("UNTIL="):
                raw_value = part.split("=", 1)[1]
                try:
                    parsed_until = pendulum.parse(raw_value)
                except pendulum.parsing.exceptions.ParserError:
                    logger.error("Unable to parse UNTIL value %s", raw_value)
                    continue
                if isinstance(parsed_until, pendulum.DateTime):
                    source = parsed_until
                    if parsed_until.timezone is None:
                        source = parsed_until.set(tz=start.timezone)
                elif isinstance(parsed_until, pendulum.Date):
                    source = pendulum.datetime(
                        parsed_until.year,
                        parsed_until.month,
                        parsed_until.day,
                        tz=start.timezone,
                    )
                else:
                    logger.warning("Unsupported UNTIL value type: %s", type(parsed_until))
                    continue
                parts[idx] = "UNTIL=" + source.in_timezone("UTC").strftime("%Y%m%dT%H%M%SZ")
        return ";".join(parts)

    @staticmethod
    def _within_window(
        start: pendulum.DateTime,
        end: pendulum.DateTime,
        window_start: pendulum.DateTime,
        window_end: pendulum.DateTime,
    ) -> bool:
        """Return True if any part of the event falls within the sync window."""
        return not (end < window_start or start > window_end)
