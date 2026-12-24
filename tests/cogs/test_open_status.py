import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import maglab_events_bot.cogs.open_status as open_status_module
import maglab_events_bot.config as config_module
from maglab_events_bot.cogs.open_status import OpenStatusCog
from maglab_events_bot.config import get_settings
from maglab_events_bot.services.discord_api import SynopticImageCache
from maglab_events_bot.services.grafana import GrafanaSample
from maglab_events_bot.services.synoptic import get_synoptic_status_summary


class DummySession:
    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:  # pragma: no cover - simple setter
        self.closed = True


class TimeoutSession(DummySession):
    def get(self, *_args, **_kwargs):
        raise TimeoutError


@pytest.fixture(autouse=True)
def _ensure_discord_token(monkeypatch):
    get_settings.cache_clear()
    model_config = dict(config_module.Settings.model_config)
    model_config["env_file"] = None
    monkeypatch.setattr(config_module.Settings, "model_config", model_config, raising=False)
    monkeypatch.setenv("DISCORD_TOKEN", "token")
    yield
    get_settings.cache_clear()


def _privacy_off():
    return {"Privacy_Switch": GrafanaSample(0, datetime.now(timezone.utc))}


class DummyBot:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.reconciliation_lock = asyncio.Lock()
        self.synoptic_cache = SynopticImageCache()
        self.user = SimpleNamespace(id=42)


class PollingBot(DummyBot):
    def __init__(self) -> None:
        super().__init__()
        self.guild = PollingGuild()

    def get_guild(self, _guild_id):
        return self.guild


class PollingGuild:
    def __init__(self) -> None:
        self.fetch_count = 0

    async def fetch_scheduled_events(self):
        self.fetch_count += 1
        return []


def test_cog_unload_closes_session(monkeypatch):
    cog = OpenStatusCog(bot=DummyBot())
    dummy_session = DummySession()
    cog._http_client = dummy_session  # type: ignore[attr-defined]

    asyncio.run(cog.cog_unload())

    assert dummy_session.closed


def test_closed_grafana_switch_deletes_open_event_without_hal_status(monkeypatch):
    bot = PollingBot()
    cog = OpenStatusCog(bot=bot)
    cog._http_client = DummySession()  # type: ignore[assignment]
    deleted = False

    async def fake_grafana(**_kwargs):
        return {}

    async def fake_hal(*_args, **_kwargs):
        return None

    async def fake_image(_samples, **_kwargs):
        return b"image"

    async def fake_active_event(*_args, **_kwargs):
        return False

    async def fake_delete(guild, fragment, **_kwargs):
        nonlocal deleted
        assert guild is bot.guild
        assert fragment == "We are"
        deleted = True

    async def fake_enforce(*_args, **_kwargs):
        return None

    monkeypatch.setattr(open_status_module, "fetch_grafana_sensor_samples", fake_grafana)
    monkeypatch.setattr(
        open_status_module,
        "get_grafana_open_status",
        lambda *_args: False,
    )
    monkeypatch.setattr(open_status_module, "fetch_hal_status", fake_hal)
    monkeypatch.setattr(
        open_status_module,
        "has_active_non_fragment_event",
        fake_active_event,
    )
    monkeypatch.setattr(open_status_module, "get_synoptic_image_bytes_async", fake_image)
    monkeypatch.setattr(open_status_module, "delete_open_status_events", fake_delete)
    monkeypatch.setattr(open_status_module, "enforce_single_synoptic_image", fake_enforce)

    asyncio.run(cog._poll_hal_status_once())

    assert deleted


def test_missing_grafana_switch_does_not_fall_back_to_hal(monkeypatch):
    bot = PollingBot()
    cog = OpenStatusCog(bot=bot)
    cog._http_client = DummySession()  # type: ignore[assignment]
    deleted = False

    async def fake_grafana(**_kwargs):
        return None

    async def fake_hal(*_args, **_kwargs):
        raise AssertionError("HAL status must not decide open/closed")

    async def fake_image(_samples, **_kwargs):
        return b"image"

    async def fake_active_event(*_args, **_kwargs):
        return False

    async def fake_delete(*_args, **_kwargs):
        nonlocal deleted
        deleted = True

    async def fake_enforce(*_args, **_kwargs):
        return None

    monkeypatch.setattr(open_status_module, "fetch_grafana_sensor_samples", fake_grafana)
    monkeypatch.setattr(open_status_module, "fetch_hal_status", fake_hal)
    monkeypatch.setattr(
        open_status_module,
        "has_active_non_fragment_event",
        fake_active_event,
    )
    monkeypatch.setattr(open_status_module, "get_synoptic_image_bytes_async", fake_image)
    monkeypatch.setattr(open_status_module, "delete_open_status_events", fake_delete)
    monkeypatch.setattr(open_status_module, "enforce_single_synoptic_image", fake_enforce)

    asyncio.run(cog._poll_hal_status_once())

    assert not deleted


def test_active_calendar_event_overrides_closed_switch_for_banner(monkeypatch):
    bot = PollingBot()
    cog = OpenStatusCog(bot=bot)
    cog._http_client = DummySession()  # type: ignore[assignment]
    rendered_with_override = False

    async def fake_grafana(**_kwargs):
        return _privacy_off()

    async def fake_active_event(_guild, *, fragment, events):
        assert fragment == "We are"
        assert events == []
        return True

    async def fake_image(_samples, *, space_is_open_override, serve_cached_on_failure):
        nonlocal rendered_with_override
        rendered_with_override = space_is_open_override is True
        assert serve_cached_on_failure is False
        return b"image"

    async def fake_delete(*_args, **_kwargs):
        return None

    async def fake_enforce(*_args, **_kwargs):
        return None

    monkeypatch.setattr(open_status_module, "fetch_grafana_sensor_samples", fake_grafana)
    monkeypatch.setattr(
        open_status_module,
        "get_grafana_open_status",
        lambda *_args: False,
    )
    monkeypatch.setattr(
        open_status_module,
        "has_active_non_fragment_event",
        fake_active_event,
    )
    monkeypatch.setattr(open_status_module, "get_synoptic_image_bytes_async", fake_image)
    monkeypatch.setattr(open_status_module, "delete_open_status_events", fake_delete)
    monkeypatch.setattr(open_status_module, "enforce_single_synoptic_image", fake_enforce)

    asyncio.run(cog._poll_hal_status_once())

    assert rendered_with_override
    assert bot.guild.fetch_count == 1


def test_privacy_closes_open_event_and_suppresses_calendar_override(monkeypatch):
    bot = PollingBot()
    cog = OpenStatusCog(bot=bot)
    cog._http_client = DummySession()  # type: ignore[assignment]
    samples = {"Privacy_Switch": GrafanaSample(1, datetime.now(timezone.utc))}
    deleted = False

    async def fake_grafana(**_kwargs):
        return samples

    async def fake_active_event(*_args, **_kwargs):
        return True

    async def fake_image(_samples, *, space_is_open_override, serve_cached_on_failure):
        assert space_is_open_override is None
        assert serve_cached_on_failure is False
        return b"image"

    async def fake_hal(*_args, **_kwargs):
        raise AssertionError("Privacy must not create an open-status event")

    async def fake_delete(_guild, fragment, **_kwargs):
        nonlocal deleted
        assert fragment == "We are"
        deleted = True
        return []

    async def fake_enforce(*_args, **_kwargs):
        return None

    monkeypatch.setattr(open_status_module, "fetch_grafana_sensor_samples", fake_grafana)
    monkeypatch.setattr(open_status_module, "get_grafana_open_status", lambda *_args: True)
    monkeypatch.setattr(open_status_module, "has_active_non_fragment_event", fake_active_event)
    monkeypatch.setattr(open_status_module, "get_synoptic_image_bytes_async", fake_image)
    monkeypatch.setattr(open_status_module, "fetch_hal_status", fake_hal)
    monkeypatch.setattr(open_status_module, "delete_open_status_events", fake_delete)
    monkeypatch.setattr(open_status_module, "enforce_single_synoptic_image", fake_enforce)

    asyncio.run(cog._poll_hal_status_once())

    assert deleted


@pytest.mark.parametrize(
    "switch,hal_mode,active",
    [
        (None, "missing", False),
        (False, "missing", False),
        (True, "missing", False),
        (True, "empty", False),
        (True, "sensors", True),
        (True, "sensors", False),
    ],
)
def test_poll_enforces_image_once_for_every_status_branch(monkeypatch, switch, hal_mode, active):
    import pendulum

    bot = PollingBot()
    cog = OpenStatusCog(bot)
    cog._http_client = DummySession()
    updated_events = [object()]
    enforced = []

    async def fake_grafana(**kwargs):
        return _privacy_off()

    async def fake_active(*args, **kwargs):
        return active

    async def fake_image(*args, **kwargs):
        return b"image"

    async def fake_hal(*args, **kwargs):
        if hal_mode == "missing":
            return None
        return SimpleNamespace(
            sensors=[] if hal_mode == "empty" else [object()], scraped_at=pendulum.now("UTC")
        )

    async def fake_update(*args, **kwargs):
        return updated_events

    async def fake_enforce(*args, **kwargs):
        enforced.append(kwargs["events"])

    monkeypatch.setattr(open_status_module, "fetch_grafana_sensor_samples", fake_grafana)
    monkeypatch.setattr(open_status_module, "get_grafana_open_status", lambda *args: switch)
    monkeypatch.setattr(open_status_module, "has_active_non_fragment_event", fake_active)
    monkeypatch.setattr(open_status_module, "get_synoptic_image_bytes_async", fake_image)
    monkeypatch.setattr(open_status_module, "fetch_hal_status", fake_hal)
    monkeypatch.setattr(open_status_module, "delete_open_status_events", fake_update)
    monkeypatch.setattr(open_status_module, "ensure_open_status_event", fake_update)
    monkeypatch.setattr(open_status_module, "format_hal_sensor_table", lambda *args: "description")
    monkeypatch.setattr(open_status_module, "enforce_single_synoptic_image", fake_enforce)
    asyncio.run(cog._poll_hal_status_once())
    assert enforced == [
        updated_events if switch is False or (switch is True and hal_mode == "sensors") else []
    ]


def test_unresponsive_grafana_marks_dashboard_unknown(monkeypatch):
    cog = OpenStatusCog(bot=PollingBot())
    cog._http_client = TimeoutSession()  # type: ignore[assignment]
    published = []

    async def fake_image(_samples, **_kwargs):
        return b"image"

    async def fake_reconcile(_guild, samples, *_args, **kwargs):
        published.append(get_synoptic_status_summary(samples, **kwargs).space)

    async def fake_enforce(*_args, **_kwargs):
        return None

    monkeypatch.setattr(open_status_module, "enforce_single_synoptic_image", fake_enforce)
    monkeypatch.setattr(open_status_module, "get_synoptic_image_bytes_async", fake_image)
    monkeypatch.setattr(cog._status_channel, "reconcile", fake_reconcile)

    asyncio.run(cog._poll_hal_status_once())

    assert published == ["Unknown"]


def test_unexpected_error_does_not_stop_status_polling(monkeypatch):
    cog = OpenStatusCog(bot=PollingBot())

    async def failing_poll():
        raise ValueError("unexpected sensor value")

    monkeypatch.setattr(cog, "_poll_hal_status_once", failing_poll)

    asyncio.run(cog.poll_hal_status.coro(cog))


@pytest.mark.parametrize("switch", [True, False])
def test_unknown_privacy_never_publishes_open(monkeypatch, switch):
    cog = OpenStatusCog(bot=PollingBot())
    cog._http_client = DummySession()  # type: ignore[assignment]
    reconciled = []

    async def fake_grafana(**_kwargs):
        return {"Open Switch": GrafanaSample(int(switch), datetime.now(timezone.utc))}

    async def fake_active_event(*_args, **_kwargs):
        return True

    async def fake_image(_samples, *, space_is_open_override, **_kwargs):
        assert space_is_open_override is None
        return b"image"

    async def fake_reconcile(_guild, events, is_open, calendar_forces_open):
        reconciled.append((is_open, calendar_forces_open))
        return events

    async def fake_enforce(*_args, **_kwargs):
        return None

    monkeypatch.setattr(open_status_module, "fetch_grafana_sensor_samples", fake_grafana)
    monkeypatch.setattr(open_status_module, "has_active_non_fragment_event", fake_active_event)
    monkeypatch.setattr(open_status_module, "get_synoptic_image_bytes_async", fake_image)
    monkeypatch.setattr(open_status_module, "enforce_single_synoptic_image", fake_enforce)
    monkeypatch.setattr(cog, "_reconcile_open_event", fake_reconcile)

    asyncio.run(cog._poll_hal_status_once())

    assert reconciled == [(None if switch else False, False)]
