"""Data models used across services and tasks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

import pendulum


def _format_instance_uid(uid: str, start_time: pendulum.DateTime) -> str:
    """Return a stable per-occurrence UID by combining UID and UTC start."""
    normalized_start = start_time.in_timezone("UTC").replace(second=0, microsecond=0)
    return f"{uid}::{normalized_start.to_iso8601_string()}"


@dataclass(slots=True)
class HalSensorReading:
    name: str
    status: str
    last_update_display: str


@dataclass(slots=True)
class HalStatus:
    status_text: str
    sensors: List[HalSensorReading]
    scraped_at: pendulum.DateTime

    @property
    def is_open(self) -> bool:
        return self.status_text.lower().startswith("we are open")


@dataclass(slots=True)
class CalendarEvent:
    uid: str
    name: str
    description: str
    start_time: pendulum.DateTime
    end_time: pendulum.DateTime
    location: str
    weekly_pattern: bool = False
    recurring: bool = False
    recurrence_start: Optional[pendulum.DateTime] = None

    @property
    def instance_uid(self) -> str:
        return _format_instance_uid(self.uid, self.recurrence_start or self.start_time)


@dataclass(slots=True)
class CancelledCalendarEvent:
    uid: str
    name: str
    start_time: pendulum.DateTime
    end_time: pendulum.DateTime
    location: str
    description: Optional[str] = None
    recurrence_start: Optional[pendulum.DateTime] = None

    @property
    def instance_uid(self) -> str:
        return _format_instance_uid(self.uid, self.recurrence_start or self.start_time)
