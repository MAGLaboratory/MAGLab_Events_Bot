"""Render MAGLab's synoptic view from live Grafana sensor samples."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import platform
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Tuple
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from maglab_events_bot.services.grafana import (
    GrafanaSample,
    coerce_grafana_bool,
    last_active_sample_key,
    sample_is_fresh,
)

logger = logging.getLogger(__name__)

# Configure Cairo on Windows if needed
if platform.system() == "Windows":
    os.environ.setdefault(
        "PATH",
        os.environ.get("PATH", "") + r";C:\\Program Files\\UniConvertor-2.0rc5\\dlls",
    )

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
TEMPLATE_PATH = Path(__file__).resolve().parent.parent / "data/static/maglab_synoptic_template.svg"
DEFAULT_SIZE = (800, 320)
DISCORD_VIEW_BOX = "-40 72 1187.5 475"
TECH_BAD_AFTER_MINUTES = 15
MOTION_ACTIVE_MINUTES = 20
# Working sensors report every 5 to 10 minutes; allow a couple of missed readings.
SENSOR_STALE_MINUTES = 30
MAGLAB_TIMEZONE = ZoneInfo("America/Los_Angeles")
OPEN_COLOR = "#2ecc40"
CLOSED_COLOR = "#c62828"
UNKNOWN_COLOR = "#555555"

SYNOPTIC_FIELDS = (
    "Open Switch",
    "Privacy_Switch",
    "Front Door",
    "Pod Bay Door",
    "Office Motion",
    "Shop Motion",
    "ConfRm Motion",
    "ElecRm Motion",
    "ShopB Motion",
    "Bay Temp",
    "Outdoor Temp",
    "ShopB Temp",
    "ConfRm Temp",
    "ElecRm Temp",
)

DOORS = {
    "Pod Bay Door": "Pod-Bay-Door",
    "Front Door": "Front-Door",
}
MOTION_SENSORS = {
    "Shop Motion": "Shop",
    "Office Motion": "Office",
    "ShopB Motion": "ShopB",
    "ElecRm Motion": "ElecRm",
    "ConfRm Motion": "ConfRm",
}
TEMPERATURE_SENSORS = {
    "Bay Temp": "Bay",
    "ShopB Temp": "ShopB",
    "ElecRm Temp": "ElecRm",
    "ConfRm Temp": "ConfRm",
    "Outdoor Temp": "Outdoor",
}


@dataclass(frozen=True)
class SynopticStatusSummary:
    """Human-readable values shared by the image and Discord status channel."""

    space: str
    front_door: str
    pod_bay_door: str
    temperatures: Tuple[Tuple[str, str], ...]
    updated_date: str
    updated_time: str
    last_motion: str


def _elements_by_id(root: ElementTree.Element) -> dict[str, ElementTree.Element]:
    return {
        element_id: element
        for element in root.iter()
        if (element_id := element.get("id")) is not None
    }


def _set_visibility(
    elements: Mapping[str, ElementTree.Element], element_id: str, show: bool
) -> None:
    elements[element_id].set("visibility", "visible" if show else "hidden")


def _set_style(
    elements: Mapping[str, ElementTree.Element],
    element_id: str,
    property_name: str,
    value: str,
) -> None:
    element = elements[element_id]
    declarations: dict[str, str] = {}
    for declaration in element.get("style", "").split(";"):
        if ":" not in declaration:
            continue
        name, current_value = declaration.split(":", 1)
        declarations[name.strip()] = current_value.strip()
    declarations[property_name] = value
    element.set("style", ";".join(f"{name}:{current}" for name, current in declarations.items()))


def _set_text(elements: Mapping[str, ElementTree.Element], element_id: str, value: str) -> None:
    element = elements[element_id]
    child = next(iter(element), None)
    if child is None:
        element.text = value
    else:
        child.text = value


def _is_tech_bad(
    samples: Mapping[str, GrafanaSample],
    now: datetime,
) -> bool:
    if not samples:
        return True
    latest = max(sample.sampled_at for sample in samples.values())
    age_seconds = (now - latest).total_seconds()
    return age_seconds > TECH_BAD_AFTER_MINUTES * 60


def _sensor_failed(
    samples: Mapping[str, GrafanaSample],
    field: str,
    tech_bad: bool,
    now: datetime,
) -> bool:
    """Whether one sensor's last reading is too old, or absent, to show as current."""

    sample = samples.get(field)
    return (
        tech_bad
        or sample is None
        or not sample_is_fresh(sample.sampled_at, SENSOR_STALE_MINUTES, now)
    )


def _active_binary(
    samples: Mapping[str, GrafanaSample],
    field: str,
    max_age_minutes: int | None = None,
    now: datetime | None = None,
) -> bool:
    sample = samples.get(field)
    if sample is None:
        return False
    if max_age_minutes is not None and not sample_is_fresh(
        sample.sampled_at,
        max_age_minutes,
        now,
    ):
        return False
    return coerce_grafana_bool(sample.value) is True


def privacy_switch_state(
    samples: Mapping[str, GrafanaSample], now: datetime | None = None
) -> bool | None:
    """Return the privacy switch state, or None when it cannot be confirmed as off."""

    sample = samples.get("Privacy_Switch")
    if sample is None:
        return None
    value = coerce_grafana_bool(sample.value)
    if value is False and not sample_is_fresh(sample.sampled_at, SENSOR_STALE_MINUTES, now):
        return None
    return value


def _public_samples(
    samples: Mapping[str, GrafanaSample], now: datetime
) -> Mapping[str, GrafanaSample]:
    """Withhold occupancy readings unless the privacy switch state is known."""

    if privacy_switch_state(samples, now) is not None:
        return samples
    return {field: sample for field, sample in samples.items() if field in TEMPERATURE_SENSORS}


def _temperature_text(
    samples: Mapping[str, GrafanaSample],
    field: str,
    tech_bad: bool,
    now: datetime,
) -> str:
    sample = samples.get(field)
    if (
        sample is None
        or _sensor_failed(samples, field, tech_bad, now)
        or not isinstance(sample.value, (int, float))
    ):
        return "XX°C"
    celsius = sample.value / 1000
    rounded_celsius = math.floor(celsius + 0.5)
    return f"{rounded_celsius}°C"


def _space_state(
    samples: Mapping[str, GrafanaSample],
    tech_bad: bool,
    privacy_enabled: bool,
    now: datetime,
    space_is_open_override: bool | None = None,
) -> Tuple[str, str, str]:
    if privacy_enabled:
        return "#e0e0d5", CLOSED_COLOR, "Closed"
    if privacy_switch_state(samples, now) is None:
        return "#e0d5d5", UNKNOWN_COLOR, "Unknown"
    if space_is_open_override is True:
        return "#ffffff", OPEN_COLOR, "Open"
    if tech_bad:
        return "#e0d5d5", UNKNOWN_COLOR, "Unknown"
    if _active_binary(samples, "Open Switch", MOTION_ACTIVE_MINUTES, now):
        return "#ffffff", OPEN_COLOR, "Open"
    return "#e0e0d5", CLOSED_COLOR, "Closed"


def _render_openness(
    elements: Mapping[str, ElementTree.Element],
    samples: Mapping[str, GrafanaSample],
    tech_bad: bool,
    privacy_enabled: bool,
    now: datetime,
    space_is_open_override: bool | None,
) -> None:
    floor, color, label = _space_state(
        samples, tech_bad, privacy_enabled, now, space_is_open_override
    )
    _set_style(elements, "Space-Floor", "fill", floor)
    _set_style(elements, "Space_Openness", "fill", color)
    _set_text(elements, "Space_Openness", label)


def _render_doors(
    elements: Mapping[str, ElementTree.Element],
    samples: Mapping[str, GrafanaSample],
    tech_bad: bool,
    privacy_enabled: bool,
    now: datetime,
) -> None:
    for field, prefix in DOORS.items():
        is_open = not privacy_enabled and _active_binary(samples, field)
        open_ids: Tuple[str, ...]
        if prefix == "Pod-Bay-Door":
            open_ids = (f"{prefix}_Open-0", f"{prefix}_Open-1")
        else:
            open_ids = (f"{prefix}_Open",)
        failure_visible = not privacy_enabled and _sensor_failed(samples, field, tech_bad, now)
        for open_id in open_ids:
            _set_visibility(elements, open_id, not failure_visible and is_open)
            _set_style(elements, open_id, "stroke", OPEN_COLOR)
        _set_visibility(elements, f"{prefix}_Closed", not failure_visible and not is_open)
        _set_style(elements, f"{prefix}_Closed", "stroke", CLOSED_COLOR)
        _set_visibility(elements, f"{prefix}_Fail", failure_visible)


def _render_motion(
    elements: Mapping[str, ElementTree.Element],
    samples: Mapping[str, GrafanaSample],
    tech_bad: bool,
    privacy_enabled: bool,
    now: datetime,
) -> None:
    for field, prefix in MOTION_SENSORS.items():
        active = not privacy_enabled and _active_binary(
            samples,
            field,
            MOTION_ACTIVE_MINUTES,
            now,
        )
        failure_visible = not privacy_enabled and _sensor_failed(samples, field, tech_bad, now)
        _set_visibility(elements, f"{prefix}-Motion_Motion", not failure_visible and active)
        _set_visibility(elements, f"{prefix}-Motion_Fail", failure_visible)
        _set_style(
            elements,
            f"{prefix}-Motion_Enclosure",
            "stroke",
            "#ff0000" if failure_visible else "#000000",
        )


def _render_computers(
    elements: Mapping[str, ElementTree.Element],
    tech_bad: bool,
) -> None:
    for prefix in ("HAL", "Daisy"):
        _set_visibility(elements, f"{prefix}_Fail", tech_bad)
        _set_style(
            elements,
            f"{prefix}_Enclosure",
            "stroke",
            "#ff0000" if tech_bad else "#000000",
        )


def _render_temperatures(
    elements: Mapping[str, ElementTree.Element],
    samples: Mapping[str, GrafanaSample],
    tech_bad: bool,
    now: datetime,
) -> None:
    for field, prefix in TEMPERATURE_SENSORS.items():
        failed = _sensor_failed(samples, field, tech_bad, now)
        temperature_id = f"{prefix}-Temp_Temperature"
        enclosure_id = f"{prefix}-Temp_Enclosure"
        _set_text(
            elements,
            temperature_id,
            _temperature_text(samples, field, tech_bad, now),
        )
        temperature = elements[temperature_id]
        _set_style(elements, temperature_id, "font-size", "28px")
        text_child = next(iter(temperature), None)
        if text_child is not None:
            text_child.set("x", "20")
            text_child.set("y", "30")

        # The upstream SVG uses a Unicode thermometer emoji, which CairoSVG's
        # server font renders as a missing-glyph square. Draw a portable vector
        # thermometer instead.
        _set_visibility(elements, f"{prefix}-Temp_Symbol", False)
        sensor_group = elements[f"{prefix}-Temp"]
        icon_color = "#ffffff" if prefix == "Outdoor" else "#000000"
        icon = ElementTree.SubElement(
            sensor_group,
            f"{{{SVG_NAMESPACE}}}g",
            {"id": f"{prefix}-Temp_Vector-Symbol"},
        )
        ElementTree.SubElement(
            icon,
            f"{{{SVG_NAMESPACE}}}path",
            {
                "d": "M 8,7 V 25",
                "fill": "none",
                "stroke": icon_color,
                "stroke-width": "2.4",
                "stroke-linecap": "round",
            },
        )
        ElementTree.SubElement(
            icon,
            f"{{{SVG_NAMESPACE}}}circle",
            {"cx": "8", "cy": "29.5", "r": "4.5", "fill": icon_color},
        )

        elements[enclosure_id].set("width", "86")
        elements[enclosure_id].set("height", "36")
        elements[f"{prefix}-Temp_Bk-Slash"].set("d", "m 0,0 86,36")
        elements[f"{prefix}-Temp_Fw-Slash"].set("d", "m 86,0 -86,36")
        _set_visibility(elements, f"{prefix}-Temp_Fail", failed)
        healthy_color = "#ffffff" if prefix == "Outdoor" else "#000000"
        _set_style(
            elements,
            enclosure_id,
            "stroke",
            "#ff0000" if failed else healthy_color,
        )

    # Stay in each sensor's upstream area while retaining at least eight SVG
    # units of clearance from nearby walls, labels, and motion enclosures.
    temperature_positions = {
        "Outdoor-Temp": "translate(168,76)",
        "Bay-Temp": "translate(300,255)",
        "ConfRm-Temp": "translate(827,240)",
        "ShopB-Temp": "translate(590,292)",
        "ElecRm-Temp": "translate(864,331)",
    }
    for element_id, transform in temperature_positions.items():
        elements[element_id].set("transform", transform)


def _door_state(
    samples: Mapping[str, GrafanaSample],
    field: str,
    tech_bad: bool,
    privacy_enabled: bool,
    now: datetime,
) -> Tuple[str, str]:
    if privacy_enabled:
        return "Closed", CLOSED_COLOR
    if _sensor_failed(samples, field, tech_bad, now):
        return "Unknown", UNKNOWN_COLOR
    if _active_binary(samples, field):
        return "Open", OPEN_COLOR
    return "Closed", CLOSED_COLOR


def _last_updated_text(samples: Mapping[str, GrafanaSample]) -> Tuple[str, str]:
    if not samples:
        return "Updated: unavailable", ""
    latest = max(sample.sampled_at for sample in samples.values()).astimezone(MAGLAB_TIMEZONE)
    hour = latest.strftime("%I").lstrip("0") or "0"
    return (
        f"Updated {latest.month}/{latest.day}/{latest:%y}",
        f"{hour}:{latest:%M %p %Z}",
    )


def _formatted_sample_time(sampled_at: datetime) -> str:
    local_time = sampled_at.astimezone(MAGLAB_TIMEZONE)
    hour = local_time.strftime("%I").lstrip("0") or "0"
    return f"{local_time.month}/{local_time.day}/{local_time:%y} {hour}:{local_time:%M %p %Z}"


def _last_motion_text(
    samples: Mapping[str, GrafanaSample],
    privacy_enabled: bool,
) -> str:
    if privacy_enabled:
        return "No motion"
    motion_samples = [
        sample
        for field in MOTION_SENSORS
        if (sample := samples.get(last_active_sample_key(field))) is not None
    ]
    if not motion_samples:
        return "Unavailable"
    latest = max(motion_samples, key=lambda sample: sample.sampled_at)
    return _formatted_sample_time(latest.sampled_at)


def get_synoptic_status_summary(
    samples: Mapping[str, GrafanaSample],
    *,
    now: datetime | None = None,
    space_is_open_override: bool | None = None,
) -> SynopticStatusSummary:
    """Return the same interpreted conditions displayed by the synoptic renderer."""

    current_time = now or datetime.now(timezone.utc)
    samples = _public_samples(samples, current_time)
    tech_bad = _is_tech_bad(samples, current_time)
    privacy_enabled = privacy_switch_state(samples, current_time) is True
    updated_date, updated_time = _last_updated_text(samples)
    return SynopticStatusSummary(
        space=_space_state(
            samples, tech_bad, privacy_enabled, current_time, space_is_open_override
        )[2],
        front_door=_door_state(samples, "Front Door", tech_bad, privacy_enabled, current_time)[0],
        pod_bay_door=_door_state(samples, "Pod Bay Door", tech_bad, privacy_enabled, current_time)[
            0
        ],
        temperatures=tuple(
            (
                prefix,
                _temperature_text(samples, field, tech_bad, current_time),
            )
            for field, prefix in TEMPERATURE_SENSORS.items()
        ),
        updated_date=updated_date,
        updated_time=updated_time,
        last_motion=_last_motion_text(samples, privacy_enabled),
    )


def synoptic_image_state_key(
    samples: Mapping[str, GrafanaSample],
    *,
    now: datetime | None = None,
    space_is_open_override: bool | None = None,
) -> str:
    """Hash visible sensor state while ignoring the informational update timestamp."""

    current_time = now or datetime.now(timezone.utc)
    samples = _public_samples(samples, current_time)
    tech_bad = _is_tech_bad(samples, current_time)
    privacy_enabled = privacy_switch_state(samples, current_time) is True
    space_label = _space_state(
        samples, tech_bad, privacy_enabled, current_time, space_is_open_override
    )[2]
    visible_state: list[object] = [
        tech_bad,
        privacy_enabled,
        space_label,
    ]
    visible_state.extend(
        _door_state(samples, field, tech_bad, privacy_enabled, current_time)[0] for field in DOORS
    )
    visible_state.extend(
        (
            field,
            not tech_bad
            and not privacy_enabled
            and _active_binary(samples, field, MOTION_ACTIVE_MINUTES, current_time),
            not privacy_enabled and _sensor_failed(samples, field, tech_bad, current_time),
        )
        for field in MOTION_SENSORS
    )
    visible_state.extend(
        (
            field,
            _temperature_text(samples, field, tech_bad, current_time),
        )
        for field in TEMPERATURE_SENSORS
    )
    return hashlib.sha1(repr(tuple(visible_state)).encode("utf-8")).hexdigest()


def _append_safe_area_summary(
    root: ElementTree.Element,
    samples: Mapping[str, GrafanaSample],
    tech_bad: bool,
    privacy_enabled: bool,
    now: datetime,
    space_is_open_override: bool | None,
) -> None:
    """Put essential state inside Discord's shallow list-card center crop."""

    floor_color, space_color, space_label = _space_state(
        samples,
        tech_bad,
        privacy_enabled,
        now,
        space_is_open_override,
    )
    front_label, front_color = _door_state(samples, "Front Door", tech_bad, privacy_enabled, now)
    pod_bay_label, pod_bay_color = _door_state(
        samples, "Pod Bay Door", tech_bad, privacy_enabled, now
    )

    group = ElementTree.SubElement(
        root,
        f"{{{SVG_NAMESPACE}}}g",
        {"id": "Discord-Safe-Area-Summary"},
    )
    ElementTree.SubElement(
        group,
        f"{{{SVG_NAMESPACE}}}rect",
        {
            "x": "-25",
            "y": "185",
            "width": "275",
            "height": "245",
            "fill": floor_color,
            "stroke": "#000000",
            "stroke-width": "2",
        },
    )

    def add_text(x: str, y: str, value: str, size: str, color: str, weight: str = "normal") -> None:
        node = ElementTree.SubElement(
            group,
            f"{{{SVG_NAMESPACE}}}text",
            {
                "x": x,
                "y": y,
                "font-family": "DejaVu Sans, sans-serif",
                "font-size": size,
                "font-weight": weight,
                "fill": color,
            },
        )
        node.text = value

    add_text("-8", "215", "Space", "28", "#000000")
    add_text("-8", "250", space_label, "36", space_color)
    ElementTree.SubElement(
        group,
        f"{{{SVG_NAMESPACE}}}path",
        {"d": "M -10,262 H 235", "stroke": "#000000", "stroke-width": "1"},
    )
    add_text("-8", "285", "Pod Bay Door", "24", "#000000")
    add_text("-8", "312", pod_bay_label, "30", pod_bay_color)
    add_text("-8", "337", "Front Door", "24", "#000000")
    add_text("-8", "364", front_label, "30", front_color)
    ElementTree.SubElement(
        group,
        f"{{{SVG_NAMESPACE}}}path",
        {"d": "M -10,374 H 235", "stroke": "#000000", "stroke-width": "1"},
    )
    updated_date, updated_time = _last_updated_text(samples)
    add_text("-8", "397", updated_date, "24", "#000000")
    add_text("-8", "420", updated_time, "24", "#000000")


def render_synoptic_svg(
    samples: Mapping[str, GrafanaSample],
    *,
    now: datetime | None = None,
    template_path: Path = TEMPLATE_PATH,
    space_is_open_override: bool | None = None,
) -> bytes:
    """Apply the website backend's conditions to the local SVG template."""

    root = ElementTree.parse(template_path).getroot()
    root.set("viewBox", DISCORD_VIEW_BOX)
    root.set("width", str(DEFAULT_SIZE[0]))
    root.set("height", str(DEFAULT_SIZE[1]))
    elements = _elements_by_id(root)

    current_time = now or datetime.now(timezone.utc)
    samples = _public_samples(samples, current_time)
    tech_bad = _is_tech_bad(samples, current_time)
    privacy_enabled = privacy_switch_state(samples, current_time) is True

    _render_openness(
        elements,
        samples,
        tech_bad,
        privacy_enabled,
        current_time,
        space_is_open_override,
    )
    _render_doors(elements, samples, tech_bad, privacy_enabled, current_time)
    _render_motion(elements, samples, tech_bad, privacy_enabled, current_time)
    _render_computers(elements, tech_bad)
    _render_temperatures(elements, samples, tech_bad, current_time)
    _append_safe_area_summary(
        root,
        samples,
        tech_bad,
        privacy_enabled,
        current_time,
        space_is_open_override,
    )
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)


def generate_synoptic_image(
    samples: Mapping[str, GrafanaSample],
    output_path: Path,
    target_size: Tuple[int, int] = DEFAULT_SIZE,
    *,
    space_is_open_override: bool | None = None,
) -> Path | None:
    """Render a Discord-sized PNG from a Grafana snapshot."""

    output_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Keep the optional native rendering stack out of bot startup so a
        # broken Cairo installation does not stop calendar/status polling.
        import cairosvg

        svg_content = render_synoptic_svg(
            samples,
            space_is_open_override=space_is_open_override,
        )
        cairosvg.svg2png(
            bytestring=svg_content,
            write_to=str(output_path),
            output_width=target_size[0],
            output_height=target_size[1],
        )
        return output_path
    except Exception as exc:  # pylint: disable=broad-except
        logger.exception("Failed to render synoptic PNG: %s", exc)
        return None
