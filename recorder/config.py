"""Recorder configuration (defaults match PROJECT_SPEC: 20 Hz, all candidate channel groups)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Optional

GROUPS = ("core", "position", "dynamics", "tyres", "lap", "energy")


@dataclass(frozen=True)
class Config:
    sample_rate_hz: float = 20.0
    channel_groups: tuple[str, ...] = GROUPS
    # Seconds between attempts to open the shared memory while the game is not running.
    reconnect_interval_s: float = 1.0
    # If neither the physics nor the graphics packet id changes for this long, the
    # connection is re-opened to find out whether the game is gone (see AcConnection).
    stale_timeout_s: float = 3.0
    # Optional restart signal: a drop of the session distance counter bigger than this
    # many metres counts as a session restart. Disabled (None) until verified live.
    restart_distance_drop_m: Optional[float] = None
    log_dir: str = "logs"
    log_level: str = "INFO"
    data_dir: str = "data"

    # --- R-03 lap retention policy (all thresholds are unverified defaults; see docs/laps.md) ---
    min_lap_time_ms: int = 10_000
    # Heuristic validity: AC exposes no validity flag. A lap with MORE than this many tyres
    # outside the track limits at any sample, or any penalty time added during the lap, is
    # discarded. Evidence is stored in every kept lap so the rule can be refined from real data.
    max_tyres_out: int = 2
    # A lap whose first recorded sample is later than this into the lap is a partial lap (the
    # recorder was started mid-lap). A standing-start lap 1 starts a second or two late: fine.
    max_start_offset_ms: int = 5_000
    # Ticks to wait after the lap counter increments for the game's last-lap time to update.
    lap_time_wait_ticks: int = 3

    def __post_init__(self) -> None:
        if self.min_lap_time_ms < 0 or self.max_start_offset_ms < 0:
            raise ValueError("min_lap_time_ms and max_start_offset_ms must be >= 0")
        if not 0 <= self.max_tyres_out <= 4:
            raise ValueError("max_tyres_out must be 0..4")
        if self.lap_time_wait_ticks < 0:
            raise ValueError("lap_time_wait_ticks must be >= 0")
        if not 0 < self.sample_rate_hz <= 200:
            raise ValueError("sample_rate_hz must be in (0, 200]")
        unknown = [g for g in self.channel_groups if g not in GROUPS]
        if unknown:
            raise ValueError(f"unknown channel group(s) {unknown}; valid: {list(GROUPS)}")
        if not self.channel_groups:
            raise ValueError("channel_groups must not be empty")
        if self.reconnect_interval_s <= 0 or self.stale_timeout_s <= 0:
            raise ValueError("reconnect_interval_s and stale_timeout_s must be > 0")
        if self.restart_distance_drop_m is not None and self.restart_distance_drop_m <= 0:
            raise ValueError("restart_distance_drop_m must be > 0 or null")
        if not isinstance(logging.getLevelName(self.log_level.upper()), int):
            raise ValueError(f"invalid log_level {self.log_level!r}")

    @property
    def sample_period_s(self) -> float:
        return 1.0 / self.sample_rate_hz

    def with_overrides(self, **kwargs: Any) -> "Config":
        """Return a copy with every non-None keyword applied."""
        return replace(self, **{k: v for k, v in kwargs.items() if v is not None})

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Config":
        valid = {f.name for f in fields(cls)}
        unknown = set(data) - valid
        if unknown:
            raise ValueError(f"unknown config key(s): {sorted(unknown)}")
        data = dict(data)
        if "channel_groups" in data:
            data["channel_groups"] = tuple(data["channel_groups"])
        return cls(**data)

    @classmethod
    def from_file(cls, path: str | Path) -> "Config":
        with open(path, "r", encoding="utf-8") as fh:
            return cls.from_dict(json.load(fh))
