"""R-02: registry of telemetry channels.

Every channel has a name (unit in the name where practical), a unit, a group, the shared-memory
source field and a getter that returns a plain Python value or None. None means "unavailable";
it is never replaced by 0.

All channels are UNVERIFIED until checked in a live game (see VERIFIED below and
docs/channels.md). Lap validity is deliberately absent: AC's standard shared memory has no
validity flag. R-03 will define a policy from raw signals such as ``tyres_out``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from recorder.ac_shared_memory import AcPages
from recorder.config import GROUPS

Getter = Callable[[AcPages], Optional[Any]]

WHEELS = ("fl", "fr", "rl", "rr")  # AC order: front-left, front-right, rear-left, rear-right
DAMAGE_ZONES = ("front", "rear", "left", "right", "centre")
INT32_MAX = 2**31 - 1

# Channel names confirmed (units, scale, update behaviour) in a live game. Fill in during the
# live verification step; docs/channels.md is generated from this.
VERIFIED: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Channel:
    name: str
    unit: str
    group: str
    source: str
    description: str
    getter: Getter

    @property
    def verified(self) -> bool:
        return self.name in VERIFIED


def _num(value: Any, decimals: int) -> Optional[Any]:
    if isinstance(value, float):
        return round(value, decimals) if math.isfinite(value) else None
    return value


def _field(page: str, field: str, *, index: Optional[int] = None, decimals: int = 3) -> Getter:
    def getter(pages: AcPages) -> Optional[Any]:
        value = getattr(getattr(pages, page), field)
        if index is not None:
            value = value[index]
        return _num(value, decimals)

    return getter


def _source(page: str, field: str, index: Optional[int] = None) -> str:
    return f"{page}.{field}" + (f"[{index}]" if index is not None else "")


def _channel(
    name: str,
    unit: str,
    group: str,
    page: str,
    field: str,
    description: str,
    *,
    index: Optional[int] = None,
    decimals: int = 3,
    transform: Optional[Callable[[Any], Optional[Any]]] = None,
) -> Channel:
    base = _field(page, field, index=index, decimals=decimals)
    if transform is None:
        getter = base
    else:

        def getter(pages: AcPages, _base: Getter = base) -> Optional[Any]:
            value = _base(pages)
            return None if value is None else transform(value)

    return Channel(name, unit, group, _source(page, field, index), description, getter)


def _gear(raw: int) -> int:
    return int(raw) - 1  # AC: 0 = reverse, 1 = neutral, 2 = first


def _time_or_none(raw: int) -> Optional[int]:
    # 0 means "no time set yet"; INT32_MAX is a "not set" sentinel in some AC versions.
    return None if raw <= 0 or raw >= INT32_MAX else int(raw)


def _positive_or_none(raw: int) -> Optional[int]:
    return None if raw <= 0 else int(raw)


def _track_distance(pages: AcPages) -> Optional[float]:
    length = pages.track_length_m
    position = pages.graphics.normalizedCarPosition
    if length is None or not math.isfinite(position):
        return None
    return round(position * length, 2)


def _build_all() -> list[Channel]:
    c: list[Channel] = []

    # core: driver controls
    c.append(_channel("speed_kmh", "km/h", "core", "physics", "speedKmh", "Car speed", decimals=2))
    c.append(_channel("rpm", "rpm", "core", "physics", "rpms", "Engine speed"))
    c.append(
        _channel(
            "gear", "-1=R, 0=N, 1..n", "core", "physics", "gear",
            "Selected gear (AC raw value minus 1)", transform=_gear,
        )
    )
    c.append(_channel("throttle", "0..1", "core", "physics", "gas", "Throttle pedal"))
    c.append(_channel("brake", "0..1", "core", "physics", "brake", "Brake pedal"))
    c.append(
        _channel(
            "steering", "as exposed by AC", "core", "physics", "steerAngle",
            "Steering input (range/unit to confirm live)", decimals=4,
        )
    )

    # position
    c.append(
        _channel(
            "spline_position", "0..1", "position", "graphics", "normalizedCarPosition",
            "Position along the track spline", decimals=5,
        )
    )
    c.append(
        Channel(
            "track_distance_m", "m", "position",
            "graphics.normalizedCarPosition * static.trackSPlineLength",
            "Distance along the lap from the start line", _track_distance,
        )
    )
    c.append(
        _channel(
            "distance_traveled_m", "m", "position", "graphics", "distanceTraveled",
            "Distance driven in the session (meaning to confirm live)", decimals=2,
        )
    )
    for i, axis in enumerate("xyz"):
        c.append(
            _channel(
                f"world_{axis}_m", "m", "position", "graphics", "carCoordinates",
                f"World position, {axis} axis", index=i, decimals=2,
            )
        )
    for i, axis in enumerate("xyz"):
        c.append(
            _channel(
                f"velocity_{axis}_ms", "m/s", "position", "physics", "velocity",
                f"World velocity, {axis} axis", index=i,
            )
        )

    # dynamics
    for i, axis in enumerate("xyz"):
        c.append(
            _channel(
                f"accel_{axis}_g", "g", "dynamics", "physics", "accG",
                f"Acceleration, {axis} axis (axis meaning to confirm live)", index=i,
            )
        )
    for i, w in enumerate(WHEELS):
        c.append(
            _channel(
                f"wheel_speed_{w}_rad_s", "rad/s", "dynamics", "physics", "wheelAngularSpeed",
                f"Wheel angular speed, {w.upper()}", index=i, decimals=2,
            )
        )
    for i, w in enumerate(WHEELS):
        c.append(
            _channel(
                f"suspension_travel_{w}_m", "m", "dynamics", "physics", "suspensionTravel",
                f"Suspension travel, {w.upper()}", index=i, decimals=5,
            )
        )
    for i, w in enumerate(WHEELS):
        c.append(
            _channel(
                f"wheel_load_{w}_n", "N", "dynamics", "physics", "wheelLoad",
                f"Wheel load, {w.upper()}", index=i, decimals=1,
            )
        )

    # tyres
    for i, w in enumerate(WHEELS):
        c.append(
            _channel(
                f"tyre_core_temp_{w}_c", "degC", "tyres", "physics", "tyreCoreTemperature",
                f"Tyre core temperature, {w.upper()}", index=i, decimals=1,
            )
        )
    for i, w in enumerate(WHEELS):
        c.append(
            _channel(
                f"tyre_pressure_{w}_psi", "psi", "tyres", "physics", "wheelsPressure",
                f"Tyre pressure, {w.upper()}", index=i, decimals=2,
            )
        )
    for i, w in enumerate(WHEELS):
        c.append(
            _channel(
                f"tyre_wear_{w}", "AC wear value (scale to confirm live)", "tyres", "physics",
                "tyreWear", f"Tyre wear, {w.upper()}", index=i, decimals=4,
            )
        )

    # lap and session
    c.append(_channel("lap_count", "laps", "lap", "graphics", "completedLaps", "Completed laps"))
    c.append(
        _channel(
            "lap_time_ms", "ms", "lap", "graphics", "iCurrentTime", "Current lap time so far"
        )
    )
    c.append(
        _channel(
            "last_lap_time_ms", "ms", "lap", "graphics", "iLastTime",
            "Last completed lap time (null until one exists)", transform=_time_or_none,
        )
    )
    c.append(
        _channel(
            "best_lap_time_ms", "ms", "lap", "graphics", "iBestTime",
            "Best lap time of the session (null until one exists)", transform=_time_or_none,
        )
    )
    c.append(
        _channel(
            "sector_index", "0-based", "lap", "graphics", "currentSectorIndex",
            "Current sector",
        )
    )
    c.append(
        _channel(
            "last_sector_time_ms", "ms", "lap", "graphics", "lastSectorTime",
            "Last sector time (null until one exists)", transform=_positive_or_none,
        )
    )
    c.append(
        _channel(
            "in_pit", "bool", "lap", "graphics", "isInPit", "In the pit box", transform=bool
        )
    )
    c.append(
        _channel(
            "in_pit_lane", "bool", "lap", "graphics", "isInPitLane", "In the pit lane",
            transform=bool,
        )
    )
    c.append(
        _channel(
            "tyres_out", "count", "lap", "physics", "numberOfTyresOut",
            "Tyres outside the track limits (candidate input for the R-03 validity policy)",
        )
    )
    c.append(
        _channel(
            "penalty_time_s", "s", "lap", "graphics", "penaltyTime",
            "Accumulated penalty time (candidate input for the R-03 validity policy)",
            decimals=2,
        )
    )

    # energy and condition
    c.append(_channel("fuel_l", "l", "energy", "physics", "fuel", "Fuel in tank", decimals=2))
    for i, zone in enumerate(DAMAGE_ZONES):
        c.append(
            _channel(
                f"damage_{zone}", "AC damage value (scale to confirm live)", "energy",
                "physics", "carDamage", f"Car damage, {zone} (zone order to confirm live)",
                index=i, decimals=2,
            )
        )
    return c


ALL_CHANNELS: tuple[Channel, ...] = tuple(_build_all())
ELAPSED_MS = "elapsed_ms"  # added by the sampler itself, always first


def build_channels(groups: Iterable[str] = GROUPS) -> tuple[Channel, ...]:
    wanted = set(groups)
    unknown = wanted - set(GROUPS)
    if unknown:
        raise ValueError(f"unknown channel group(s): {sorted(unknown)}")
    return tuple(ch for ch in ALL_CHANNELS if ch.group in wanted)


def channels_markdown() -> str:
    """Generate docs/channels.md (a test keeps the checked-in copy in sync)."""
    lines = [
        "# Telemetry channels (R-02)",
        "",
        "Generated by `python -m recorder.main channels --markdown`. Do not edit by hand.",
        "",
        "Unavailable values are `null`, never `0`. Floats are rounded to the decimals the channel "
        "needs to keep file size down. **Verified** means units, scale and update behaviour were "
        "confirmed in a live game; nothing is guaranteed until then.",
        "",
        "| Channel | Unit | Group | Source field | Description | Verified |",
        "|---|---|---|---|---|---|",
        f"| `{ELAPSED_MS}` | ms | core | recorder clock | Milliseconds since the session "
        "(or its last restart) started; always present | no |",
    ]
    for ch in ALL_CHANNELS:
        lines.append(
            f"| `{ch.name}` | {ch.unit} | {ch.group} | `{ch.source}` | {ch.description} | "
            f"{'yes' if ch.verified else 'no'} |"
        )
    lines += [
        "",
        "## Not provided",
        "",
        "- **Lap validity:** not exposed by AC's standard shared memory. R-03 defines a policy "
        "(candidate signals: `tyres_out`, `penalty_time_s`).",
        "- **Player name and identity:** never read.",
        "- **RSS Formula Hybrid 2026-specific channels:** deferred.",
        "",
    ]
    return "\n".join(lines)
