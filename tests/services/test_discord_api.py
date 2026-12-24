import asyncio
from dataclasses import dataclass, field

import discord
import pendulum
import pytest

from maglab_events_bot.models.events import CalendarEvent
from maglab_events_bot.services import discord_api


@dataclass
class StubEvent:
    id: int
    name: str
    start_time: pendulum.DateTime
    end_time: pendulum.DateTime
    location: str = "MAG Laboratory"
    status: discord.EventStatus = discord.EventStatus.scheduled
    description: str | None = ""
    cover_image: object | None = None
    creator_id: int | None = 42
    edits: list[dict] = field(default_factory=list)
    deleted: bool = False

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        if "image" in kwargs:
            self.cover_image = object() if kwargs["image"] is not None else None
        return self

    async def delete(self):
        self.deleted = True


def test_pick_synoptic_target_prefers_active_non_we():
    now = pendulum.now("UTC")
    active_main = StubEvent(1, "Main Event", now.subtract(minutes=10), now.add(hours=1))
    active_we = StubEvent(2, "We are OPEN", now.subtract(minutes=5), now.add(minutes=30))
    upcoming = StubEvent(3, "Future Event", now.add(hours=2), now.add(hours=3))

    target = discord_api.pick_synoptic_target([active_main, active_we, upcoming], "UTC")
    assert target is active_main


class StubGuild:
    def __init__(self, guild_id: int = 123) -> None:
        self.id = guild_id


@pytest.mark.parametrize(
    "title",
    [
        "[Online] Public Business Meeting",
        "[ONLINE] Public Business Meeting",
        "[ online ] Planning Meeting",
        "Online Public Business Meeting",
        "Planning Meeting (online)",
    ],
)
def test_online_event_does_not_count_as_active_event(monkeypatch, title):
    now = pendulum.now("UTC")
    remote_event = StubEvent(
        1,
        title,
        now.subtract(minutes=10),
        now.add(minutes=50),
    )

    async def fake_fetch_relevant_events(_guild):
        return [remote_event]

    monkeypatch.setattr(discord_api, "fetch_relevant_events", fake_fetch_relevant_events)

    assert (
        asyncio.run(discord_api.has_active_non_fragment_event(StubGuild(), fragment="We are"))
        is False
    )


@pytest.mark.parametrize(
    "title",
    [
        "[Cancelled] Open House",
        "(CANCEL) Open House",
        "~~canceled~~ Open House",
        "_CaNcElLeD_ Open House",
        "Open House - CANCELLED",
        "Cancellation notice",
    ],
)
def test_cancelled_title_does_not_count_as_active_event(title):
    now = pendulum.now("UTC")
    event = StubEvent(1, title, now.subtract(minutes=10), now.add(minutes=50))

    assert (
        asyncio.run(
            discord_api.has_active_non_fragment_event(
                StubGuild(),
                fragment="We are",
                events=[event],
            )
        )
        is False
    )


def test_cancelled_title_does_not_hide_another_active_event():
    now = pendulum.now("UTC")
    canceled = StubEvent(1, "[Cancelled] Open House", now.subtract(minutes=10), now.add(minutes=50))
    open_event = StubEvent(2, "Workshop", now.subtract(minutes=10), now.add(minutes=50))

    assert asyncio.run(
        discord_api.has_active_non_fragment_event(
            StubGuild(),
            fragment="We are",
            events=[canceled, open_event],
        )
    )


def test_enforce_single_synoptic_image_sets_and_clears(monkeypatch):
    now = pendulum.now("UTC")
    active = StubEvent(1, "Main Event", now.subtract(minutes=5), now.add(minutes=55))
    previous = StubEvent(2, "Previous Event", now.subtract(hours=2), now.subtract(minutes=1))

    async def fake_fetch_relevant_events(_guild):
        return [active, previous]

    monkeypatch.setattr(discord_api, "fetch_relevant_events", fake_fetch_relevant_events)
    previous.cover_image = object()

    cache = discord_api.SynopticImageCache()
    cache.update(123, event_id=previous.id, content_hash="old-hash")
    guild = StubGuild()

    # Initial enforcement attaches image to active event
    asyncio.run(
        discord_api.enforce_single_synoptic_image(
            guild,
            b"image-bytes",
            "UTC",
            cache=cache,
        )
    )
    assert active.edits and active.edits[-1]["image"] == b"image-bytes"
    assert previous.edits[-1]["image"] is None

    # Second call with same image avoids duplicate edits
    asyncio.run(
        discord_api.enforce_single_synoptic_image(
            guild,
            b"image-bytes",
            "UTC",
            cache=cache,
        )
    )
    assert len([edit for edit in active.edits if edit.get("image")]) == 1

    # Changing image causes update and clears previous target
    new_bytes = b"new-image"
    asyncio.run(
        discord_api.enforce_single_synoptic_image(
            guild,
            new_bytes,
            "UTC",
            cache=cache,
        )
    )
    assert active.edits[-1]["image"] == new_bytes
    assert any(edit.get("image") is None for edit in previous.edits)


def test_enforce_skips_noop_clears_and_uses_semantic_state_key(monkeypatch):
    now = pendulum.now("UTC")
    active = StubEvent(1, "Main Event", now.subtract(minutes=5), now.add(minutes=55))
    untouched = StubEvent(2, "Future Event", now.add(hours=1), now.add(hours=2))

    async def fail_fetch(_guild):
        raise AssertionError("provided event snapshot should be reused")

    monkeypatch.setattr(discord_api, "fetch_relevant_events", fail_fetch)
    cache = discord_api.SynopticImageCache()
    guild = StubGuild()

    asyncio.run(
        discord_api.enforce_single_synoptic_image(
            guild,
            b"first timestamped image",
            "UTC",
            cache=cache,
            events=[active, untouched],
            image_state_key="same-visible-state",
        )
    )
    asyncio.run(
        discord_api.enforce_single_synoptic_image(
            guild,
            b"second timestamped image",
            "UTC",
            cache=cache,
            events=[active, untouched],
            image_state_key="same-visible-state",
        )
    )

    assert len(active.edits) == 1
    assert untouched.edits == []


def test_enforce_retries_after_image_upload_failure(monkeypatch):
    now = pendulum.now("UTC")
    active = StubEvent(1, "Main Event", now.subtract(minutes=5), now.add(minutes=55))
    attempts = 0

    async def flaky_apply(_event, _image):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("rate limited")

    monkeypatch.setattr(discord_api, "_apply_event_image", flaky_apply)
    cache = discord_api.SynopticImageCache()
    guild = StubGuild()

    for _ in range(2):
        asyncio.run(
            discord_api.enforce_single_synoptic_image(
                guild,
                b"image",
                "UTC",
                cache=cache,
                events=[active],
                image_state_key="state",
            )
        )

    assert attempts == 2


def test_find_matching_discord_event_prefers_uid_marker():
    start_time = pendulum.now("UTC").replace(second=0, microsecond=0)
    calendar_event = CalendarEvent(
        uid="uid-123",
        name="Curator Hours",
        description="Updated description",
        start_time=start_time,
        end_time=start_time.add(hours=2),
        location="MAG Laboratory",
    )

    existing = StubEvent(1, "Curator Hours", calendar_event.start_time, calendar_event.end_time)
    existing.description = discord_api.apply_uid_marker(
        "Original description", calendar_event.instance_uid
    )

    match = discord_api.find_matching_discord_event([existing], calendar_event)
    assert match is existing


def test_find_matching_discord_event_requires_start_time_with_legacy_uid():
    now = pendulum.now("UTC").replace(second=0, microsecond=0)
    existing = StubEvent(1, "Curator Hours", now, now.add(hours=2))
    existing.description = discord_api.apply_uid_marker("Original description", "legacy-uid")

    calendar_event = CalendarEvent(
        uid="legacy-uid",
        name="Curator Hours",
        description="Updated description",
        start_time=now.add(days=1),
        end_time=now.add(days=1, hours=2),
        location="MAG Laboratory",
    )

    match = discord_api.find_matching_discord_event([existing], calendar_event)
    assert match is None


def test_find_matching_discord_event_reschedules_singleton_uid():
    start_time = pendulum.now("UTC").replace(second=0, microsecond=0)
    existing = StubEvent(1, "Curator Hours", start_time, start_time.add(hours=2))
    existing.description = discord_api.apply_uid_marker(
        "Original description", "singleton-uid::" + start_time.to_iso8601_string()
    )

    calendar_event = CalendarEvent(
        uid="singleton-uid",
        name="Curator Hours",
        description="Updated description",
        start_time=start_time.add(hours=1),
        end_time=start_time.add(hours=3),
        location="MAG Laboratory",
    )

    match = discord_api.find_matching_discord_event([existing], calendar_event)
    assert match is existing


def test_apply_uid_marker_obeys_discord_limit():
    description = "A" * 995
    result = discord_api.apply_uid_marker(description, "uid-456")
    assert len(result) <= 1000
    assert result.endswith("uid-456]")


def test_prune_orphaned_events_removes_duplicate_keys(monkeypatch):
    now = pendulum.now("UTC").add(days=2)
    start = now
    end = start.add(hours=2)

    keeper = StubEvent(1, "Curator Hours: Ben", start, end)
    duplicate = StubEvent(2, "Curator Hours: Ben", start, end)
    keeper.description = discord_api.apply_uid_marker("", "managed")
    duplicate.description = keeper.description

    async def fake_fetch_relevant_events(_guild):
        return [keeper, duplicate]

    monkeypatch.setattr(discord_api, "fetch_relevant_events", fake_fetch_relevant_events)

    calendar_key = (
        "Curator Hours: Ben",
        start.replace(second=0, microsecond=0),
        "MAG Laboratory",
    )

    asyncio.run(
        discord_api.prune_orphaned_events(
            StubGuild(),
            [calendar_key],
            timezone_name="UTC",
            window_end=start.add(days=7),
        )
    )

    assert not keeper.deleted
    assert duplicate.deleted


@pytest.mark.parametrize("description", ["", "   ", "Details"])
def test_uid_marker_round_trip_and_replacement(description):
    marked = discord_api.apply_uid_marker(description, "first")
    assert discord_api._extract_uid_marker(marked) == "first"
    replaced = discord_api.apply_uid_marker(marked, "second")
    assert discord_api._extract_uid_marker(replaced) == "second"
    assert replaced.count("[maglab_uid:") == 1
    assert discord_api._strip_uid_marker(replaced) == description.strip()


def test_recurring_occurrence_does_not_reschedule_another_occurrence():
    start = pendulum.now("UTC").add(days=1).start_of("hour")
    occurrence = CalendarEvent(
        "series", "Workshop", "", start, start.add(hours=1), "MAG Laboratory", recurring=True
    )
    existing = StubEvent(
        1,
        occurrence.name,
        start,
        start.add(hours=1),
        description=discord_api.apply_uid_marker("", occurrence.instance_uid),
    )
    next_occurrence = CalendarEvent(
        "series",
        "Workshop",
        "",
        start.add(days=1),
        start.add(days=1, hours=1),
        "MAG Laboratory",
        recurring=True,
    )
    assert discord_api.find_matching_discord_event([existing], next_occurrence) is None


def test_pruning_only_deletes_marked_future_events_within_window():
    now = pendulum.now("UTC")
    events = [
        StubEvent(1, "Human event", now.add(days=1), now.add(days=1, hours=1)),
        StubEvent(2, "Distant event", now.add(days=30), now.add(days=30, hours=1)),
        StubEvent(3, "Expired event", now.subtract(days=1), now.subtract(hours=23)),
        StubEvent(4, "Orphan", now.add(days=2), now.add(days=2, hours=1)),
        StubEvent(5, "Active event", now.subtract(minutes=5), now.add(hours=1)),
    ]
    for event in events[1:]:
        event.description = discord_api.apply_uid_marker("", f"managed-{event.id}")
    asyncio.run(
        discord_api.prune_orphaned_events(
            StubGuild(), [], timezone_name="UTC", window_end=now.add(days=7), events=events
        )
    )
    assert [event.id for event in events if event.deleted] == [4]


def _we_are_events(now):
    start, end = now.subtract(minutes=5), now.add(minutes=5)
    calendar = StubEvent(2, "We are hosting a class", start, end)
    calendar.description = discord_api.apply_uid_marker("", "calendar")
    return (
        StubEvent(1, "We are hosting a potluck!", start, end, creator_id=999),
        calendar,
        StubEvent(3, "We are OPEN", start, end),
    )


def test_only_the_bots_own_status_event_is_deleted():
    person, calendar, status = _we_are_events(pendulum.now("UTC"))

    remaining = asyncio.run(
        discord_api.delete_open_status_events(
            StubGuild(), "We are", bot_user_id=42, events=[person, calendar, status]
        )
    )

    assert status.deleted
    assert remaining == [person, calendar]
    assert not person.deleted and not calendar.deleted


def test_only_the_bots_own_status_event_is_updated():
    person, calendar, status = _we_are_events(pendulum.now("UTC"))

    asyncio.run(
        discord_api.ensure_open_status_event(
            StubGuild(),
            status_text="We are OPEN",
            description="details",
            timezone_name="UTC",
            bot_user_id=42,
            events=[person, calendar, status],
        )
    )

    assert person.edits == [] and calendar.edits == []
    assert len(status.edits) == 1
