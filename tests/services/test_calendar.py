import asyncio
from textwrap import dedent

import pendulum

from maglab_events_bot.services.calendar import CalendarFetcher


class DummyResponse:
    def __init__(self, content: str) -> None:
        self.content = content.encode("utf-8")

    def raise_for_status(self) -> None:  # pragma: no cover - nothing to do
        return None


class DummySession:
    def __init__(self, ics_content: str) -> None:
        self._content = ics_content

    def get(self, _url: str) -> DummyResponse:  # pragma: no cover - executor wraps
        return DummyResponse(self._content)


def _format_datetime(dt: pendulum.DateTime) -> str:
    return dt.in_timezone("UTC").format("YYYYMMDDTHHmmss") + "Z"


def test_fetch_events_parses_single_event():
    now = pendulum.now("UTC")
    start = now.add(days=1).replace(second=0, microsecond=0)
    end = start.add(hours=1)

    ics = dedent(
        f"""
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-single
        DTSTART:{_format_datetime(start)}
        DTEND:{_format_datetime(end)}
        SUMMARY:Board Game Night
        DESCRIPTION:Bring games!
        LOCATION:MAG Laboratory
        END:VEVENT
        END:VCALENDAR
        """
    )

    fetcher = CalendarFetcher(session=DummySession(ics))
    events, cancellations = asyncio.run(
        fetcher.fetch_events(
            ["dummy://single"], sync_horizon_days=7, timezone_name="America/Los_Angeles"
        )
    )

    assert cancellations == []
    assert len(events) == 1
    event = events[0]
    assert event.name == "Board Game Night"
    assert event.location == "MAG Laboratory"
    assert event.start_time == start
    assert event.end_time == end
    assert event.weekly_pattern is False


def test_fetch_events_handles_all_day_and_duration():
    tz = pendulum.timezone("America/Los_Angeles")
    start_date = pendulum.now(tz).add(days=2).date()
    all_day = start_date.strftime("%Y%m%d")

    ics = dedent(
        f"""
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-allday
        DTSTART;VALUE=DATE:{all_day}
        DURATION:PT2H
        SUMMARY:Volunteer Shift
        LOCATION:MAG Laboratory
        END:VEVENT
        END:VCALENDAR
        """
    )

    fetcher = CalendarFetcher(session=DummySession(ics))
    events, _ = asyncio.run(
        fetcher.fetch_events(
            ["dummy://allday"], sync_horizon_days=7, timezone_name="America/Los_Angeles"
        )
    )

    assert len(events) == 1
    event = events[0]
    assert event.name == "Volunteer Shift"
    assert event.end_time > event.start_time


def test_fetch_events_expands_recurring_with_cancellation():
    now = pendulum.now("UTC").replace(second=0, microsecond=0)
    start = now.add(days=1)
    end = start.add(hours=1)
    cancelled_start = start.add(days=1)

    ics = dedent(
        f"""
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-recur
        DTSTART:{_format_datetime(start)}
        DTEND:{_format_datetime(end)}
        SUMMARY:Daily Meetup
        LOCATION:MAG Laboratory
        RRULE:FREQ=DAILY;COUNT=3
        END:VEVENT
        BEGIN:VEVENT
        UID:test-recur
        DTSTART:{_format_datetime(cancelled_start)}
        DTEND:{_format_datetime(cancelled_start.add(hours=1))}
        STATUS:CANCELLED
        RECURRENCE-ID:{_format_datetime(cancelled_start)}
        END:VEVENT
        END:VCALENDAR
        """
    )

    fetcher = CalendarFetcher(session=DummySession(ics))
    events, cancellations = asyncio.run(
        fetcher.fetch_events(
            ["dummy://recur"], sync_horizon_days=7, timezone_name="America/Los_Angeles"
        )
    )

    # Expect two events (one cancelled occurrence removed)
    assert len(events) == 2
    assert all(not event.weekly_pattern for event in events)
    assert len(cancellations) == 1
    cancellation = cancellations[0]
    assert cancellation.uid == "test-recur"
    assert cancellation.name == "Daily Meetup"
    assert cancellation.start_time == cancelled_start
    assert cancellation.end_time == cancelled_start.add(hours=1)
    assert cancellation.location == "MAG Laboratory"


def test_indefinite_weekly_event_can_define_regular_hours():
    start = pendulum.now("UTC").add(days=1).replace(second=0, microsecond=0)
    ics = dedent(
        f"""
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-weekly
        DTSTART:{_format_datetime(start)}
        DTEND:{_format_datetime(start.add(hours=1))}
        SUMMARY:Weekly Workshop
        RRULE:FREQ=WEEKLY
        END:VEVENT
        END:VCALENDAR
        """
    )

    events, _ = asyncio.run(
        CalendarFetcher(session=DummySession(ics)).fetch_events(
            ["dummy://weekly"], sync_horizon_days=15, timezone_name="America/Los_Angeles"
        )
    )

    assert events
    assert all(event.weekly_pattern for event in events)


def test_fetch_events_emits_single_event_cancellation():
    now = pendulum.now("UTC").replace(second=0, microsecond=0)
    start = now.add(days=1)
    end = start.add(hours=1)

    ics = dedent(
        f"""
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-cancelled-single
        DTSTART:{_format_datetime(start)}
        DTEND:{_format_datetime(end)}
        SUMMARY:Cancelled Workshop
        DESCRIPTION:No longer happening
        LOCATION:MAG Laboratory
        STATUS:CANCELLED
        END:VEVENT
        END:VCALENDAR
        """
    )

    fetcher = CalendarFetcher(session=DummySession(ics))
    events, cancellations = asyncio.run(
        fetcher.fetch_events(
            ["dummy://cancelled-single"],
            sync_horizon_days=7,
            timezone_name="America/Los_Angeles",
        )
    )

    assert events == []
    assert len(cancellations) == 1
    cancellation = cancellations[0]
    assert cancellation.uid == "test-cancelled-single"
    assert cancellation.name == "Cancelled Workshop"
    assert cancellation.start_time == start
    assert cancellation.end_time == end


def test_fetch_events_honors_exdate_cancellations():
    now = pendulum.now("UTC").replace(second=0, microsecond=0)
    start = now.add(days=1)
    end = start.add(hours=1)
    skipped_start = start.add(days=1)

    ics = dedent(
        f"""
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-exdate
        DTSTART:{_format_datetime(start)}
        DTEND:{_format_datetime(end)}
        SUMMARY:Support Hours
        LOCATION:MAG Laboratory
        RRULE:FREQ=DAILY;COUNT=3
        EXDATE:{_format_datetime(skipped_start)}
        END:VEVENT
        END:VCALENDAR
        """
    )

    fetcher = CalendarFetcher(session=DummySession(ics))
    events, cancellations = asyncio.run(
        fetcher.fetch_events(
            ["dummy://exdate"], sync_horizon_days=7, timezone_name="America/Los_Angeles"
        )
    )

    assert len(events) == 2
    assert len(cancellations) == 1
    cancellation = cancellations[0]
    assert cancellation.uid == "test-exdate"
    assert cancellation.name == "Support Hours"
    assert cancellation.location == "MAG Laboratory"
    assert cancellation.start_time == skipped_start
    assert cancellation.end_time == skipped_start.add(hours=1)


def test_fetch_events_uses_exception_start_time():
    now = pendulum.now("UTC").replace(second=0, microsecond=0)
    start = now.add(days=1)
    end = start.add(hours=1)
    moved_start = start.add(hours=3)
    moved_end = moved_start.add(hours=2)

    ics = dedent(
        f"""
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-exception
        DTSTART:{_format_datetime(start)}
        DTEND:{_format_datetime(end)}
        SUMMARY:Workshop Night
        LOCATION:MAG Laboratory
        RRULE:FREQ=WEEKLY
        END:VEVENT
        BEGIN:VEVENT
        UID:test-exception
        RECURRENCE-ID:{_format_datetime(start)}
        DTSTART:{_format_datetime(moved_start)}
        DTEND:{_format_datetime(moved_end)}
        SUMMARY:Workshop Night (Moved)
        LOCATION:MAG Laboratory
        END:VEVENT
        END:VCALENDAR
        """
    )

    fetcher = CalendarFetcher(session=DummySession(ics))
    events, cancellations = asyncio.run(
        fetcher.fetch_events(
            ["dummy://exception"],
            sync_horizon_days=13,
            timezone_name="America/Los_Angeles",
        )
    )

    assert cancellations == []
    assert len(events) == 2

    moved_event = next(e for e in events if e.start_time == moved_start)
    assert moved_event.end_time == moved_end
    assert moved_event.name == "Workshop Night (Moved)"
    assert moved_event.weekly_pattern is False
    assert next(e for e in events if e.start_time != moved_start).weekly_pattern is True


def test_fetch_events_includes_events_overlap_window():
    now = pendulum.now("UTC").replace(second=0, microsecond=0)
    start = now.add(days=1)
    long_end = start.add(days=10)

    ics = dedent(
        f"""
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-long
        DTSTART:{_format_datetime(start)}
        DTEND:{_format_datetime(long_end)}
        SUMMARY:Build Week
        LOCATION:MAG Laboratory
        END:VEVENT
        END:VCALENDAR
        """
    )

    fetcher = CalendarFetcher(session=DummySession(ics))
    events, cancellations = asyncio.run(
        fetcher.fetch_events(
            ["dummy://long"], sync_horizon_days=7, timezone_name="America/Los_Angeles"
        )
    )

    assert cancellations == []
    assert len(events) == 1
    event = events[0]
    assert event.start_time == start
    assert event.end_time == long_end


def _fetch_ics_at(components, window_start, *, days=7):
    ics = "BEGIN:VCALENDAR\nVERSION:2.0\n" + components + "\nEND:VCALENDAR\n"
    return asyncio.run(
        CalendarFetcher(DummySession(ics)).fetch_events(
            ["dummy://calendar"],
            sync_horizon_days=days,
            timezone_name="America/Los_Angeles",
            window_start=window_start,
            strict=True,
        )
    )


def test_recurring_event_overlapping_window_and_boundary_is_included():
    window = pendulum.datetime(2026, 10, 10, 12, tz="UTC")
    events, _ = _fetch_ics_at(
        """BEGIN:VEVENT
UID:overlap
DTSTART:20261010T110000Z
DTEND:20261010T130000Z
RRULE:FREQ=DAILY;COUNT=3
SUMMARY:Workshop
END:VEVENT""",
        window,
        days=1,
    )
    assert [event.start_time.hour for event in events] == [11, 11]
    assert events[0].end_time > window
    events_at_start, _ = _fetch_ics_at(
        """BEGIN:VEVENT
UID:boundary
DTSTART:20261010T120000Z
DTEND:20261010T130000Z
RRULE:FREQ=DAILY;COUNT=2
END:VEVENT""",
        window,
        days=1,
    )
    assert len(events_at_start) == 2


def test_rdates_share_cancellation_and_exception_handling_without_duplicates():
    window = pendulum.datetime(2026, 10, 10, tz="UTC")
    events, cancellations = _fetch_ics_at(
        """BEGIN:VEVENT
UID:rdates
DTSTART:20261010T110000Z
DTEND:20261010T130000Z
SUMMARY:Workshop
RRULE:FREQ=DAILY;COUNT=2
RDATE:20261011T110000Z,20261012T110000Z,20261013T110000Z
EXDATE:20261012T110000Z
END:VEVENT
BEGIN:VEVENT
UID:rdates
RECURRENCE-ID:20261013T110000Z
DTSTART:20261013T140000Z
DTEND:20261013T160000Z
SUMMARY:Moved Workshop
END:VEVENT""",
        window,
    )
    assert len(events) == 3
    assert len(cancellations) == 1
    assert cancellations[0].start_time.day == 12
    moved = next(event for event in events if event.name == "Moved Workshop")
    assert moved.start_time.hour == 14
    assert moved.instance_uid.endswith("2026-10-13T11:00:00Z")


def test_moved_occurrence_from_outside_window_is_included():
    events, _ = _fetch_ics_at(
        """BEGIN:VEVENT
UID:moved
DTSTART:20261001T110000Z
DTEND:20261001T130000Z
RRULE:FREQ=WEEKLY
SUMMARY:Workshop
END:VEVENT
BEGIN:VEVENT
UID:moved
RECURRENCE-ID:20261008T110000Z
DTSTART:20261010T110000Z
DTEND:20261010T130000Z
END:VEVENT""",
        pendulum.datetime(2026, 10, 10, tz="UTC"),
        days=1,
    )
    assert len(events) == 1
    assert events[0].start_time.day == 10
    assert events[0].recurrence_start.day == 8


def test_floating_datetime_keeps_local_hour():
    events, _ = _fetch_ics_at(
        """BEGIN:VEVENT
UID:floating
DTSTART:20261010T110000
DTEND:20261010T130000
SUMMARY:Workshop
END:VEVENT""",
        pendulum.datetime(2026, 10, 10, tz="America/Los_Angeles"),
    )
    assert events[0].start_time.in_timezone("America/Los_Angeles").hour == 11


def test_strict_fetch_rejects_partial_snapshot_and_empty_feed_list():
    import pytest
    import requests

    class PartlyFailedSession:
        def get(self, url):
            if url == "failed":
                raise requests.ConnectionError("feed unavailable")
            return DummyResponse("BEGIN:VCALENDAR\nVERSION:2.0\nEND:VCALENDAR")

    fetcher = CalendarFetcher(PartlyFailedSession())
    with pytest.raises(requests.ConnectionError):
        asyncio.run(
            fetcher.fetch_events(
                ["ok", "failed"], sync_horizon_days=7, timezone_name="UTC", strict=True
            )
        )
    with pytest.raises(ValueError, match="At least one"):
        asyncio.run(fetcher.fetch_events([], sync_horizon_days=7, timezone_name="UTC", strict=True))


def test_strict_fetch_does_not_silently_drop_invalid_recurrence():
    import pytest

    with pytest.raises(ValueError):
        _fetch_ics_at(
            """BEGIN:VEVENT
UID:invalid
DTSTART:20261010T110000Z
DTEND:20261010T130000Z
RRULE:FREQ=INVALID
END:VEVENT""",
            pendulum.datetime(2026, 10, 10, tz="UTC"),
        )


def test_rdate_only_event_and_explicit_rdate_cancellation():
    events, cancellations = _fetch_ics_at(
        """BEGIN:VEVENT
UID:rdate-only
DTSTART:20261010T110000Z
DTEND:20261010T130000Z
SUMMARY:Workshop
RDATE:20261011T110000Z
END:VEVENT
BEGIN:VEVENT
UID:rdate-only
RECURRENCE-ID:20261011T110000Z
STATUS:CANCELLED
END:VEVENT""",
        pendulum.datetime(2026, 10, 10, tz="UTC"),
    )
    assert len(events) == len(cancellations) == 1
    assert events[0].start_time.day == 10
    assert cancellations[0].start_time.day == 11
    assert cancellations[0].name == "Workshop"


def _fetch_across_dst(ics: str) -> tuple[list, list]:
    return asyncio.run(
        CalendarFetcher(session=DummySession(ics)).fetch_events(
            ["dummy://dst"],
            sync_horizon_days=7,
            timezone_name="America/Los_Angeles",
            window_start=pendulum.datetime(2026, 10, 31, tz="UTC"),
        )
    )


def test_fetch_events_keeps_utc_recurrence_instants_across_dst():
    ics = dedent(
        """
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-dst-utc
        DTSTART:20261031T230000Z
        DTEND:20261101T000000Z
        SUMMARY:UTC Daily
        RRULE:FREQ=DAILY;COUNT=3
        EXDATE:20261101T230000Z
        END:VEVENT
        END:VCALENDAR
        """
    )

    events, cancellations = _fetch_across_dst(ics)

    assert [event.start_time for event in events] == [
        pendulum.datetime(2026, 10, 31, 23, tz="UTC"),
        pendulum.datetime(2026, 11, 2, 23, tz="UTC"),
    ]
    assert [c.start_time for c in cancellations] == [pendulum.datetime(2026, 11, 1, 23, tz="UTC")]


def test_fetch_events_keeps_local_recurrence_wall_clock_across_dst():
    ics = dedent(
        """
        BEGIN:VCALENDAR
        VERSION:2.0
        BEGIN:VEVENT
        UID:test-dst-local
        DTSTART;TZID=America/Los_Angeles:20261031T160000
        DTEND;TZID=America/Los_Angeles:20261031T170000
        SUMMARY:Local Daily
        RRULE:FREQ=DAILY;COUNT=3
        EXDATE;TZID=America/Los_Angeles:20261101T160000
        END:VEVENT
        END:VCALENDAR
        """
    )

    events, cancellations = _fetch_across_dst(ics)

    assert [event.start_time for event in events] == [
        pendulum.datetime(2026, 10, 31, 23, tz="UTC"),
        pendulum.datetime(2026, 11, 3, 0, tz="UTC"),
    ]
    assert [c.start_time for c in cancellations] == [pendulum.datetime(2026, 11, 2, 0, tz="UTC")]


def test_zero_length_entries_only_warn_inside_the_sync_window(caplog):
    now = pendulum.now("UTC").replace(second=0, microsecond=0)

    def fetch(start):
        ics = dedent(
            f"""
            BEGIN:VCALENDAR
            VERSION:2.0
            BEGIN:VEVENT
            UID:zero-length
            DTSTART:{_format_datetime(start)}
            DTEND:{_format_datetime(start)}
            SUMMARY:Zero Length
            END:VEVENT
            END:VCALENDAR
            """
        )
        caplog.clear()
        events, _ = asyncio.run(
            CalendarFetcher(session=DummySession(ics)).fetch_events(
                ["dummy://zero"], sync_horizon_days=7, timezone_name="America/Los_Angeles"
            )
        )
        return events, [r for r in caplog.records if r.message == "calendar.event_end_adjusted"]

    assert fetch(now.subtract(years=6)) == ([], [])

    events, warnings = fetch(now.add(days=1))
    assert events[0].end_time == events[0].start_time.add(minutes=1)
    assert len(warnings) == 1
