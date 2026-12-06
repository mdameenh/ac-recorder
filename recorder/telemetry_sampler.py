"""R-02: turn a shared-memory snapshot into a telemetry sample, and measure sampling behaviour."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

from recorder.ac_shared_memory import AcPages
from recorder.channels import ELAPSED_MS, Channel

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Sample:
    values: dict[str, Any]  # channel name -> value or None; deterministic key order
    physics_packet: int
    graphics_packet: int

    def to_json(self) -> str:
        return json.dumps(self.values, separators=(",", ":"))


class TelemetrySampler:
    def __init__(self, channels: Iterable[Channel]) -> None:
        self._channels = tuple(channels)
        self._failed: set[str] = set()

    @property
    def channel_names(self) -> list[str]:
        return [ELAPSED_MS] + [ch.name for ch in self._channels]

    def sample(self, pages: AcPages, elapsed_ms: float) -> Sample:
        values: dict[str, Any] = {ELAPSED_MS: int(round(elapsed_ms))}
        for ch in self._channels:
            try:
                values[ch.name] = ch.getter(pages)
            except Exception:  # one broken channel must never stop recording
                values[ch.name] = None
                if ch.name not in self._failed:
                    self._failed.add(ch.name)
                    log.exception("channel %s failed; recording it as null", ch.name)
        return Sample(values, pages.physics.packetId, pages.graphics.packetId)


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, int(round(fraction * (len(sorted_values) - 1))))
    return sorted_values[index]


@dataclass
class SamplerStats:
    """Cadence, staleness, CPU and size figures for the 20 Hz validation (R-02)."""

    count: int = 0
    skipped_ticks: int = 0
    stale_physics: int = 0
    stale_graphics: int = 0
    bytes_total: int = 0
    wall_seconds: float = 0.0
    cpu_seconds: float = 0.0
    _intervals: list[float] = field(default_factory=list)
    _last_t: Optional[float] = None
    _last_ids: Optional[tuple[int, int]] = None

    def record(self, sample: Sample, t: float) -> None:
        """Record one sample taken at monotonic time ``t`` (seconds)."""
        self.count += 1
        self.bytes_total += len(sample.to_json()) + 1  # + newline
        if self._last_t is not None:
            self._intervals.append(t - self._last_t)
        self._last_t = t
        ids = (sample.physics_packet, sample.graphics_packet)
        if self._last_ids is not None:
            self.stale_physics += ids[0] == self._last_ids[0]
            self.stale_graphics += ids[1] == self._last_ids[1]
        self._last_ids = ids

    def break_sequence(self) -> None:
        """Call at a session boundary so intervals/staleness are not compared across it."""
        self._last_t = None
        self._last_ids = None

    def summary(self) -> dict[str, Any]:
        intervals = sorted(self._intervals)
        mean = sum(intervals) / len(intervals) if intervals else 0.0
        span = sum(intervals)
        bytes_per_sample = self.bytes_total / self.count if self.count else 0.0
        return {
            "samples": self.count,
            "effective_hz": round((len(intervals) / span), 2) if span > 0 else 0.0,
            "interval_ms_mean": round(mean * 1000, 2),
            "interval_ms_p95": round(_percentile(intervals, 0.95) * 1000, 2),
            "interval_ms_max": round((intervals[-1] if intervals else 0.0) * 1000, 2),
            "skipped_ticks": self.skipped_ticks,
            "stale_physics_samples": self.stale_physics,
            "stale_graphics_samples": self.stale_graphics,
            "cpu_percent_of_one_core": (
                round(100 * self.cpu_seconds / self.wall_seconds, 2) if self.wall_seconds else 0.0
            ),
            "json_bytes_per_sample": round(bytes_per_sample, 1),
        }


@dataclass
class _ChannelAcc:
    n: int = 0
    nulls: int = 0
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    distinct: set = field(default_factory=set)
    distinct_capped: bool = False


class ChannelReport:
    """Per-channel evidence for the live verification: all-null, constant, or varying."""

    _DISTINCT_CAP = 25

    def __init__(self, names: Iterable[str]) -> None:
        self._acc = {name: _ChannelAcc() for name in names}

    def add(self, sample: Sample) -> None:
        for name, value in sample.values.items():
            acc = self._acc.get(name)
            if acc is None:
                continue
            acc.n += 1
            if value is None:
                acc.nulls += 1
                continue
            if isinstance(value, (int, float)):
                acc.minimum = value if acc.minimum is None else min(acc.minimum, value)
                acc.maximum = value if acc.maximum is None else max(acc.maximum, value)
            if not acc.distinct_capped:
                acc.distinct.add(value)
                if len(acc.distinct) > self._DISTINCT_CAP:
                    acc.distinct_capped = True

    def rows(self) -> list[dict[str, Any]]:
        rows = []
        for name, acc in self._acc.items():
            if acc.n == 0:
                verdict = "no samples"
            elif acc.nulls == acc.n:
                verdict = "ALL NULL"
            elif not acc.distinct_capped and len(acc.distinct) == 1:
                verdict = "constant"
            else:
                verdict = "varies"
            rows.append(
                {
                    "channel": name,
                    "verdict": verdict,
                    "nulls": acc.nulls,
                    "min": acc.minimum,
                    "max": acc.maximum,
                }
            )
        return rows

    def format_table(self) -> str:
        rows = self.rows()
        width = max((len(r["channel"]) for r in rows), default=7)
        lines = [f"{'channel'.ljust(width)}  {'verdict':<10} {'nulls':>6}  {'min':>12} {'max':>12}"]
        for r in rows:
            lo = "-" if r["min"] is None else f"{r['min']:.6g}"
            hi = "-" if r["max"] is None else f"{r['max']:.6g}"
            lines.append(
                f"{r['channel'].ljust(width)}  {r['verdict']:<10} {r['nulls']:>6}  "
                f"{lo:>12} {hi:>12}"
            )
        return "\n".join(lines)
