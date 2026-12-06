"""R-03: lap boundaries, retention policy and lap times.

Input is the stream of telemetry samples (the dicts produced by TelemetrySampler) while a
Practice/Race session is live. Every lap that ends produces exactly one LapResult, either kept or
discarded with a reason, so nothing disappears silently. Only kept laps are persisted (R-04).

The game decides what a lap is: a lap ends when its completed-laps counter increments, and its time
is the game's last-lap time (which may update a few samples later; we wait up to
``lap_time_wait_ticks`` for it). We do not second-guess the game's timing, we only decide whether
the lap is worth keeping. A lap is KEPT unless (first match wins):

  pit_lane           in the pit box/lane at any sample (out-laps, in-laps, stops)
  missing_signals    a required channel was null on some sample
  too_short          fewer than 2 samples, or lap time below min_lap_time_ms
  no_lap_time        the game reported no lap time
  partial_lap        the recorder joined late: first sample is > max_start_offset_ms into the lap
  lap_time_mismatch  the samples do not cover the lap the game timed (stale / wrong lap time)
  track_limits       more than max_tyres_out tyres outside the limits at some sample (heuristic)
  penalty            penalty time was added during the lap (heuristic)

Aborted laps get the reason of what interrupted them: session_restart, session_ended,
game_disconnected, counter_reset, counter_jump.

The game resets its lap timer slightly before it increments the counter, so the last sample(s) of
a lap can read about 0 ms; ``_trim_timer_skew`` drops them. A lap that starts a moment after the
recorder's first sample (standing start, or recording began just before the line) is kept; how late
is stored in ``quality.start_offset_ms``.

Validity: AC's shared memory has no lap-validity flag. ``track_limits`` and ``penalty`` are a
conservative heuristic, and evidence (max tyres out, penalty added, whether the game's best time
improved) is attached to every result so the heuristic can be checked against the game.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from recorder.config import Config

log = logging.getLogger(__name__)

REQUIRED_CHANNELS = (
    "lap_count",
    "lap_time_ms",
    "last_lap_time_ms",
    "best_lap_time_ms",
    "spline_position",
    "track_distance_m",
    "in_pit",
    "in_pit_lane",
    "tyres_out",
    "penalty_time_s",
    "sector_index",
    "last_sector_time_ms",
)
_MUST_BE_PRESENT = ("lap_count", "lap_time_ms")

# The game's timer and counter can disagree by this much at a lap boundary (observed ~130 ms and
# the whole timer resetting one sample early), and the samples must cover the game's lap time to
# within this much.
_SKEW_MS = 1000


def missing_required_channels(channel_names) -> list[str]:
    have = set(channel_names)
    return [name for name in REQUIRED_CHANNELS if name not in have]


@dataclass
class LapResult:
    run: int  # 1 + number of session restarts so far
    number: int  # the game's lap number (completed laps + 1)
    kept: bool
    reason: Optional[str]  # None when kept
    detail: str
    lap_time_ms: Optional[int]
    samples: list[dict[str, Any]] = field(repr=False)
    sector_times_ms: list[Optional[int]] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        time_text = format_lap_time(self.lap_time_ms)
        if self.kept:
            return f"lap {self.number} {time_text} kept ({len(self.samples)} samples)"
        extra = f" ({self.detail})" if self.detail else ""
        return f"lap {self.number} {time_text} discarded: {self.reason}{extra}"


def format_lap_time(ms: Optional[int]) -> str:
    if ms is None:
        return "--:--.---"
    minutes, rest = divmod(int(ms), 60_000)
    return f"{minutes}:{rest / 1000:06.3f}"


class _Lap:
    def __init__(self, run: int, counter: int) -> None:
        self.run = run
        self.counter = counter
        self.samples: list[dict[str, Any]] = []
        self.any_pit = False
        self.bad_signals = 0
        self.max_tyres_out = 0
        self.penalty_first: Optional[float] = None
        self.penalty_max: Optional[float] = None

    @property
    def number(self) -> int:
        return self.counter + 1

    def add(self, v: Mapping[str, Any]) -> None:
        self.samples.append(dict(v))
        if v.get("in_pit") or v.get("in_pit_lane"):
            self.any_pit = True
        tyres = v.get("tyres_out")
        if isinstance(tyres, int):
            self.max_tyres_out = max(self.max_tyres_out, tyres)
        pen = v.get("penalty_time_s")
        if isinstance(pen, (int, float)):
            if self.penalty_first is None or self.penalty_max is None:
                self.penalty_first = self.penalty_max = float(pen)
            else:
                self.penalty_max = max(self.penalty_max, float(pen))
        if any(v.get(name) is None for name in _MUST_BE_PRESENT):
            self.bad_signals += 1

    @property
    def penalty_added(self) -> float:
        if self.penalty_first is None or self.penalty_max is None:
            return 0.0
        return round(self.penalty_max - self.penalty_first, 3)


def _trim_timer_skew(samples: list[dict[str, Any]]) -> None:
    """Drop samples where the game's lap timer is out of step with the counter (in place).

    At the start: if the timer is still high from the previous lap and then drops, cut up to the
    drop. At the end: the timer may already have reset to ~0 before the counter incremented, so
    cut trailing samples that sit far below the lap's peak.
    """
    for i in range(min(5, len(samples) - 1)):
        if samples[i]["lap_time_ms"] > samples[i + 1]["lap_time_ms"] + _SKEW_MS:
            del samples[: i + 1]
            break
    if not samples:
        return
    peak = max(s["lap_time_ms"] for s in samples)
    while len(samples) > 1 and samples[-1]["lap_time_ms"] < peak - _SKEW_MS:
        samples.pop()


def _quality(samples: list[dict[str, Any]]) -> dict[str, int]:
    times = [s.get("lap_time_ms") for s in samples if s.get("lap_time_ms") is not None]
    steps = [b - a for a, b in zip(times, times[1:])]
    return {
        "start_offset_ms": int(times[0]) if times else 0,
        "max_sample_gap_ms": int(max(steps)) if steps and max(steps) > 0 else 0,
    }


@dataclass
class _Pending:
    lap: _Lap
    prev_last: Optional[int]
    prev_sector: Optional[int]
    best_before: Optional[int]
    waited: int = 0


class LapDetector:
    def __init__(self, config: Config) -> None:
        self._cfg = config
        self.run = 1
        self._cur: Optional[_Lap] = None
        self._pending: Optional[_Pending] = None
        self._prev: dict[str, Any] = {}

    # -- public ------------------------------------------------------------------------------

    def observe(self, v: Mapping[str, Any]) -> list[LapResult]:
        """Feed one sample; returns the laps that ended with this sample (usually none)."""
        out: list[LapResult] = []
        counter = v.get("lap_count")
        if counter is None:
            if self._cur is not None:
                self._cur.bad_signals += 1
            self._tick_pending(v, out, count=True)
            return out

        cur = self._cur
        completed_now = False
        if cur is None:
            self._cur = _Lap(self.run, counter)
        elif counter == cur.counter:
            pass
        elif counter == cur.counter + 1:
            self._complete(cur)
            completed_now = True
            self._cur = _Lap(self.run, counter)
        else:
            reason = "counter_reset" if counter < cur.counter else "counter_jump"
            out.append(self._discard(cur, reason, f"lap counter {cur.counter} -> {counter}"))
            self._cur = _Lap(self.run, counter)

        self._cur.add(v)
        # The sample that completes a lap is not itself a "wait" tick for the lap time.
        self._tick_pending(v, out, count=not completed_now)
        self._prev = dict(v)
        return out

    def reset(self, reason: str, *, new_run: bool = False) -> list[LapResult]:
        """Abort the lap in progress (restart, session end, disconnect)."""
        out: list[LapResult] = []
        if self._pending is not None:
            self._finish_pending(self._prev.get("last_lap_time_ms"), self._prev, out, False)
        if self._cur is not None and self._cur.samples:
            out.append(self._discard(self._cur, reason, ""))
        self._cur = None
        self._prev = {}
        if new_run:
            self.run += 1
        return out

    # -- completion --------------------------------------------------------------------------

    def _complete(self, lap: _Lap) -> None:
        self._pending = _Pending(
            lap=lap,
            prev_last=self._prev.get("last_lap_time_ms"),
            prev_sector=self._prev.get("last_sector_time_ms"),
            best_before=self._prev.get("best_lap_time_ms"),
        )

    def _tick_pending(self, v: Mapping[str, Any], out: list[LapResult], *, count: bool) -> None:
        """Resolve the lap that just finished once the game has updated its last-lap time and
        last-sector time, or after ``lap_time_wait_ticks`` samples at the latest."""
        p = self._pending
        if p is None:
            return
        if count:
            p.waited += 1
        t, sector = v.get("last_lap_time_ms"), v.get("last_sector_time_ms")
        time_updated = t is not None and t != p.prev_last
        sector_updated = sector is not None and sector != p.prev_sector
        if (time_updated and sector_updated) or p.waited > self._cfg.lap_time_wait_ticks:
            self._finish_pending(t, v, out, sector_updated)

    def _finish_pending(
        self, last_time, v: Mapping[str, Any], out: list[LapResult], sector_updated: bool
    ) -> None:
        p, self._pending = self._pending, None
        if p is None:
            return
        best_after = v.get("best_lap_time_ms")
        improved = best_after is not None and (p.best_before is None or best_after < p.best_before)
        sectors = _sector_times(p.lap.samples)
        # The final sector's time is only trusted if the game's reading actually changed;
        # a reading that never changed (or equals the previous one) is stored as null, not guessed.
        sectors.append(v.get("last_sector_time_ms") if sector_updated else None)
        out.append(self._evaluate(p.lap, last_time, sectors, improved))

    # -- evaluation --------------------------------------------------------------------------

    @staticmethod
    def _evidence(lap: _Lap, samples: list[dict[str, Any]], improved: Optional[bool] = None) -> dict[str, Any]:
        return {
            "max_tyres_out": lap.max_tyres_out,
            "penalty_added_s": lap.penalty_added,
            "game_best_improved": improved,
            "quality": _quality(samples),
        }

    def _discard(self, lap: _Lap, reason: str, detail: str) -> LapResult:
        return LapResult(
            lap.run, lap.number, False, reason, detail, None, lap.samples,
            evidence=self._evidence(lap, lap.samples),
        )

    def _evaluate(
        self, lap: _Lap, lap_time: Optional[int], sectors: list[Optional[int]], improved: bool
    ) -> LapResult:
        reason, detail = self._first_failure(lap, lap_time)
        return LapResult(
            run=lap.run,
            number=lap.number,
            kept=reason is None,
            reason=reason,
            detail=detail,
            lap_time_ms=lap_time if lap_time is not None and lap_time > 0 else None,
            samples=lap.samples,
            sector_times_ms=sectors,
            evidence=self._evidence(lap, lap.samples, improved),
        )

    def _first_failure(self, lap: _Lap, lap_time: Optional[int]) -> tuple[Optional[str], str]:
        cfg = self._cfg
        if lap.any_pit:
            return "pit_lane", "in the pit box or pit lane during the lap"
        if lap.bad_signals:
            return "missing_signals", f"{lap.bad_signals} sample(s) lacked a required channel"
        _trim_timer_skew(lap.samples)
        samples = lap.samples
        if len(samples) < 2:
            return "too_short", f"{len(samples)} sample(s)"
        if lap_time is None or lap_time <= 0:
            return "no_lap_time", "the game reported no lap time"
        if lap_time < cfg.min_lap_time_ms:
            return "too_short", f"{lap_time} ms < {cfg.min_lap_time_ms} ms"
        start, peak = samples[0]["lap_time_ms"], max(s["lap_time_ms"] for s in samples)
        if start > cfg.max_start_offset_ms:
            return "partial_lap", (
                f"the recorder's first sample is {start} ms into the lap "
                f"(limit {cfg.max_start_offset_ms} ms): recording started mid-lap"
            )
        if abs(lap_time - peak) > _SKEW_MS:
            return "lap_time_mismatch", f"game lap time {lap_time} ms, samples reach {peak} ms"
        if lap.max_tyres_out > cfg.max_tyres_out:
            return "track_limits", f"{lap.max_tyres_out} tyres out (limit {cfg.max_tyres_out})"
        if lap.penalty_added > 0:
            return "penalty", f"{lap.penalty_added} s penalty added"
        return None, ""


def _sector_times(samples: list[dict[str, Any]]) -> list[Optional[int]]:
    """Sector times for all but the last sector, read where the sector index advances.

    The game updates its last-sector time a tick or so after the index changes, so the first
    value that differs from the pre-change reading within 3 samples is taken. Whether the game
    reports per-sector or cumulative times is unverified; values are stored as reported.
    """
    times: list[Optional[int]] = []
    for i in range(1, len(samples)):
        before, after = samples[i - 1].get("sector_index"), samples[i].get("sector_index")
        if before is None or after is None or after != before + 1:
            continue
        previous = samples[i - 1].get("last_sector_time_ms")
        value = None
        for j in range(i, min(i + 4, len(samples))):
            candidate = samples[j].get("last_sector_time_ms")
            if candidate is not None and candidate != previous:
                value = candidate
                break
        times.append(value)
    return times
