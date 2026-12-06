"""Synthetic telemetry sample stream for lap-detector tests.

Models a car on a circular track: ``d`` is driven time into the current lap, ``t`` the game's lap
timer. The counter increments on the sample where the car crosses the line (that sample is the
first of the new lap), exactly as the detector assumes. ``last_lag`` delays the game's last-lap
time update by that many samples; ``sector_lag`` does the same for the last-sector time.
``early_reset`` makes the game's lap timer reset that many samples BEFORE the counter increments
(seen in the real game: the last sample of a lap read 0 ms).
"""

from __future__ import annotations

from typing import Callable, Optional, Sequence, Union

LENGTH_M = 6943.0


class Stream:
    def __init__(
        self,
        lap_ms: Union[int, Sequence[int]] = 90_000,
        period: int = 50,
        *,
        counter: int = 0,
        spawn: int = 0,
        t0: int = 0,
        last: Optional[int] = None,
        best: Optional[int] = None,
        last_lag: int = 0,
        sector_lag: int = 1,
        early_reset: int = 0,
    ) -> None:
        self.laps = [lap_ms] if isinstance(lap_ms, int) else list(lap_ms)
        self.period = period
        self.counter = counter
        self.d = spawn
        self.t = t0
        self.last = last
        self.best = best
        self.last_lag = last_lag
        self.sector_lag = sector_lag
        self.early_reset = early_reset
        self.last_sector: Optional[int] = None
        self._pending_last: Optional[list] = None
        self._pending_sector: Optional[list] = None
        self._sector = min(2, int(3 * self.d / self._lap_ms()))

    def _lap_ms(self) -> int:
        return self.laps[min(self.counter, len(self.laps) - 1)]

    @staticmethod
    def sector_times(lap_ms: int) -> list[int]:
        """Distinct per-sector times that add up to the lap time (the game's per-sector reading)."""
        third = lap_ms // 3
        return [third - 1000, third + 1000, lap_ms - 2 * third]

    def _apply_last(self, value: int) -> None:
        self.last = value
        if self.best is None or value < self.best:
            self.best = value

    def _reported_time(self, lap_ms: int) -> int:
        left = lap_ms - self.d
        if self.early_reset and 0 < left <= self.early_reset * self.period:
            return self.early_reset * self.period - left  # timer already restarted from 0
        return self.t

    def tick(self, **over):
        lap_ms = self._lap_ms()
        self.d += self.period
        self.t += self.period
        if self.d >= lap_ms:
            done = self.t
            self.counter += 1
            self.d -= lap_ms
            self.t = self.d
            if self.last_lag == 0:
                self._apply_last(done)
            else:
                self._pending_last = [self.last_lag, done]
        elif self._pending_last is not None:
            self._pending_last[0] -= 1
            if self._pending_last[0] <= 0:
                self._apply_last(self._pending_last[1])
                self._pending_last = None

        spline = self.d / self._lap_ms()
        sector = min(2, int(3 * spline))
        if sector != self._sector:
            # the sector that just ended was run in the lap that was current before this tick
            self._pending_sector = [self.sector_lag, self.sector_times(lap_ms)[self._sector]]
            self._sector = sector
        elif self._pending_sector is not None:
            self._pending_sector[0] -= 1
        if self._pending_sector is not None and self._pending_sector[0] <= 0:
            self.last_sector = self._pending_sector[1]
            self._pending_sector = None

        sample = {
            "lap_count": self.counter,
            "lap_time_ms": self._reported_time(lap_ms),
            "last_lap_time_ms": self.last,
            "best_lap_time_ms": self.best,
            "spline_position": round(spline % 1.0, 5),
            "track_distance_m": round(spline * LENGTH_M, 2),
            "in_pit": False,
            "in_pit_lane": False,
            "tyres_out": 0,
            "penalty_time_s": 0.0,
            "sector_index": sector,
            "last_sector_time_ms": self.last_sector,
            "speed_kmh": 200.0,
            "elapsed_ms": 0,
        }
        sample.update(over)
        return sample


def drive(
    stream: Stream, ticks: int, mod: Optional[Callable[[int], dict]] = None
) -> list[dict]:
    return [stream.tick(**(mod(i) if mod else {})) for i in range(ticks)]


def feed(detector, samples) -> list:
    results = []
    for s in samples:
        results.extend(detector.observe(s))
    return results
