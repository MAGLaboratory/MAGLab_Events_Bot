from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree

import pytest

from maglab_events_bot.services.grafana import GrafanaSample, last_active_sample_key
from maglab_events_bot.services.synoptic import (
    SYNOPTIC_FIELDS,
    get_synoptic_status_summary,
    render_synoptic_svg,
    synoptic_image_state_key,
)


def _samples(now, **values):
    defaults = dict.fromkeys(SYNOPTIC_FIELDS, 0)
    defaults.update(
        {
            "Open Switch": 1,
            "Front Door": 1,
            "Office Motion": 1,
            "Bay Temp": 30125,
            "Outdoor Temp": 34812,
            "ShopB Temp": 34562,
            "ConfRm Temp": 28875,
            "ElecRm Temp": 33625,
        }
    )
    defaults.update(values)
    return {field: GrafanaSample(value=value, sampled_at=now) for field, value in defaults.items()}


def _by_id(svg):
    root = ElementTree.fromstring(svg)
    return root, {element.get("id"): element for element in root.iter() if element.get("id")}


def _text(element):
    return "".join(element.itertext()).strip()


def test_render_applies_open_door_motion_and_temperature_conditions():
    now = datetime.now(timezone.utc)

    root, elements = _by_id(render_synoptic_svg(_samples(now), now=now))

    assert root.get("width") == "800"
    assert root.get("height") == "320"
    assert root.get("viewBox") == "-40 72 1187.5 475"
    assert _text(elements["Space_Openness"]) == "Open"
    assert "fill:#ffffff" in elements["Space-Floor"].get("style", "")
    assert elements["Front-Door_Open"].get("visibility") == "visible"
    assert elements["Front-Door_Closed"].get("visibility") == "hidden"
    assert "stroke:#2ecc40" in elements["Front-Door_Open"].get("style", "")
    assert "stroke:#c62828" in elements["Front-Door_Closed"].get("style", "")
    assert elements["Office-Motion_Motion"].get("visibility") == "visible"
    assert _text(elements["Bay-Temp_Temperature"]) == "30°C"
    assert _text(elements["Outdoor-Temp_Temperature"]) == "35°C"
    assert elements["Bay-Temp_Symbol"].get("visibility") == "hidden"
    assert elements["Bay-Temp_Vector-Symbol"] is not None
    summary = _text(elements["Discord-Safe-Area-Summary"])
    assert summary.startswith("SpaceOpenPod Bay DoorClosedFront DoorOpenUpdated ")
    assert "/" in summary
    assert summary.endswith(("PDT", "PST"))


def test_render_privacy_masks_door_and_motion_activity():
    now = datetime.now(timezone.utc)
    samples = _samples(
        now,
        Privacy_Switch=1,
        **{"Open Switch": 1, "Front Door": 1, "Pod Bay Door": 1, "Office Motion": 1},
    )
    samples[last_active_sample_key("Office Motion")] = GrafanaSample(value=1, sampled_at=now)

    svg = render_synoptic_svg(samples, now=now, space_is_open_override=True)
    _, elements = _by_id(svg)

    assert _text(elements["Space_Space"]) == "Space"
    assert _text(elements["Space_Openness"]) == "Closed"
    assert "fill:#e0e0d5" in elements["Space-Floor"].get("style", "")
    assert elements["Front-Door_Open"].get("visibility") == "hidden"
    assert elements["Front-Door_Closed"].get("visibility") == "visible"
    assert elements["Pod-Bay-Door_Open-0"].get("visibility") == "hidden"
    assert elements["Pod-Bay-Door_Closed"].get("visibility") == "visible"
    assert elements["Office-Motion_Motion"].get("visibility") == "hidden"
    assert "SpaceClosedPod Bay DoorClosedFront DoorClosed" in _text(
        elements["Discord-Safe-Area-Summary"]
    )
    assert "privacy" not in svg.decode().casefold()


def test_privacy_still_renders_closed_when_other_samples_are_stale():
    now = datetime.now(timezone.utc)
    samples = _samples(now - timedelta(minutes=16), Privacy_Switch=1)

    _, elements = _by_id(render_synoptic_svg(samples, now=now))
    summary = get_synoptic_status_summary(samples, now=now, space_is_open_override=True)

    assert _text(elements["Space_Openness"]) == "Closed"
    assert elements["Front-Door_Closed"].get("visibility") == "visible"
    assert elements["Front-Door_Fail"].get("visibility") == "hidden"
    assert elements["Office-Motion_Fail"].get("visibility") == "hidden"
    assert (summary.space, summary.front_door, summary.pod_bay_door) == (
        "Closed",
        "Closed",
        "Closed",
    )
    assert summary.last_motion == "No motion"


def test_calendar_override_forces_only_space_status_open():
    now = datetime.now(timezone.utc)

    _, elements = _by_id(
        render_synoptic_svg(
            _samples(now, **{"Open Switch": 0, "Front Door": 0}),
            now=now,
            space_is_open_override=True,
        )
    )

    assert _text(elements["Space_Openness"]) == "Open"
    assert "SpaceOpen" in _text(elements["Discord-Safe-Area-Summary"])
    assert elements["Front-Door_Closed"].get("visibility") == "visible"


def test_closed_space_label_is_unchanged_by_recent_motion():
    now = datetime.now(timezone.utc)
    samples = _samples(now, **{"Open Switch": 0, "Office Motion": 0})
    samples[last_active_sample_key("Office Motion")] = GrafanaSample(
        value=1,
        sampled_at=now - timedelta(minutes=5),
    )

    _, active = _by_id(render_synoptic_svg(samples, now=now))

    assert _text(active["Space_Space"]) == "Space"
    assert _text(active["Space_Openness"]) == "Closed"
    assert active["Space_Openness"].get("y") == "160"
    assert "font-size:40px" in active["Space_Openness"].get("style", "")
    assert "fill:#c62828" in active["Space_Openness"].get("style", "")

    no_recent_motion = _samples(now, **{"Open Switch": 0, "Office Motion": 0})
    _, inactive = _by_id(render_synoptic_svg(no_recent_motion, now=now))

    assert _text(inactive["Space_Space"]) == "Space"
    assert _text(inactive["Space_Openness"]) == "Closed"
    assert synoptic_image_state_key(samples, now=now) == synoptic_image_state_key(
        no_recent_motion,
        now=now,
    )


def test_render_marks_entire_view_failed_when_latest_sample_is_stale():
    now = datetime.now(timezone.utc)
    stale_time = now - timedelta(minutes=16)

    _, elements = _by_id(render_synoptic_svg(_samples(stale_time), now=now))

    assert _text(elements["Space_Openness"]) == "Unknown"
    assert elements["Front-Door_Fail"].get("visibility") == "visible"
    assert elements["Office-Motion_Fail"].get("visibility") == "visible"
    assert elements["HAL_Fail"].get("visibility") == "visible"
    assert _text(elements["Bay-Temp_Temperature"]) == "XX°C"
    assert "Unknown" in _text(elements["Discord-Safe-Area-Summary"])


def test_synoptic_state_key_ignores_sample_timestamp_but_tracks_visible_changes():
    now = datetime.now(timezone.utc)
    original = _samples(now)
    newer_same_values = _samples(now + timedelta(minutes=1))
    changed_temperature = _samples(now + timedelta(minutes=1), **{"Bay Temp": 31125})

    original_key = synoptic_image_state_key(original, now=now)

    assert synoptic_image_state_key(newer_same_values, now=now) == original_key
    assert synoptic_image_state_key(changed_temperature, now=now) != original_key


def _with_old_sensors(samples, now, minutes, *fields):
    for field in fields:
        samples[field] = GrafanaSample(samples[field].value, now - timedelta(minutes=minutes))
    return samples


def test_dead_sensors_are_marked_failed_while_others_stay_current():
    now = datetime.now(timezone.utc)
    samples = _with_old_sensors(
        _samples(now), now, 31, "Outdoor Temp", "Front Door", "Office Motion"
    )

    _, elements = _by_id(render_synoptic_svg(samples, now=now))
    summary = get_synoptic_status_summary(samples, now=now)

    assert _text(elements["Outdoor-Temp_Temperature"]) == "XX°C"
    assert elements["Outdoor-Temp_Fail"].get("visibility") == "visible"
    assert elements["Front-Door_Fail"].get("visibility") == "visible"
    assert elements["Front-Door_Open"].get("visibility") == "hidden"
    assert elements["Office-Motion_Fail"].get("visibility") == "visible"
    assert summary.front_door == "Unknown"
    assert dict(summary.temperatures)["Outdoor"] == "XX°C"

    assert _text(elements["Bay-Temp_Temperature"]) == "30°C"
    assert elements["Bay-Temp_Fail"].get("visibility") == "hidden"
    assert elements["Shop-Motion_Fail"].get("visibility") == "hidden"
    assert elements["HAL_Fail"].get("visibility") == "hidden"
    assert (summary.space, summary.pod_bay_door) == ("Open", "Closed")


def test_sensor_with_a_missed_reading_is_still_current():
    now = datetime.now(timezone.utc)
    samples = _with_old_sensors(_samples(now), now, 25, "Bay Temp", "Front Door")

    summary = get_synoptic_status_summary(samples, now=now)

    assert dict(summary.temperatures)["Bay"] == "30°C"
    assert summary.front_door == "Open"


@pytest.mark.parametrize("field", ["Outdoor Temp", "Front Door", "Shop Motion"])
def test_state_key_changes_when_one_sensor_dies(field):
    now = datetime.now(timezone.utc)
    samples = _samples(now)
    before = synoptic_image_state_key(samples, now=now)

    assert synoptic_image_state_key(_with_old_sensors(samples, now, 31, field), now=now) != before


def test_privacy_hides_dead_door_and_motion_sensors():
    now = datetime.now(timezone.utc)
    samples = _with_old_sensors(
        _samples(now, Privacy_Switch=1), now, 31, "Front Door", "Office Motion"
    )

    _, elements = _by_id(render_synoptic_svg(samples, now=now))

    assert get_synoptic_status_summary(samples, now=now).front_door == "Closed"
    assert elements["Front-Door_Fail"].get("visibility") == "hidden"
    assert elements["Office-Motion_Fail"].get("visibility") == "hidden"


@pytest.mark.parametrize("privacy", ["missing", "unreadable", "stale off"])
def test_unconfirmed_privacy_withholds_occupancy_details(privacy):
    now = datetime.now(timezone.utc)
    samples = _samples(now)
    samples[last_active_sample_key("Office Motion")] = GrafanaSample(value=1, sampled_at=now)
    if privacy == "missing":
        del samples["Privacy_Switch"]
    elif privacy == "stale off":
        samples["Privacy_Switch"] = GrafanaSample(0, now - timedelta(minutes=31))
    else:
        samples["Privacy_Switch"] = GrafanaSample(None, now)

    summary = get_synoptic_status_summary(samples, now=now, space_is_open_override=True)
    _, elements = _by_id(render_synoptic_svg(samples, now=now, space_is_open_override=True))

    assert (summary.space, summary.front_door, summary.pod_bay_door) == ("Unknown",) * 3
    assert summary.last_motion == "Unavailable"
    assert dict(summary.temperatures)["Bay"] == "30°C"
    assert elements["Front-Door_Open"].get("visibility") == "hidden"
    assert elements["Office-Motion_Motion"].get("visibility") == "hidden"


def test_old_privacy_on_reading_keeps_privacy_on():
    now = datetime.now(timezone.utc)
    samples = _samples(now)
    samples["Privacy_Switch"] = GrafanaSample(1, now - timedelta(days=2))

    summary = get_synoptic_status_summary(samples, now=now, space_is_open_override=True)

    assert (summary.space, summary.front_door) == ("Closed", "Closed")
