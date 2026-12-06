"""A scripted fake of the AC shared memory, for dry runs and tests without the game.

It builds the real ctypes structures, so everything downstream (parsing, detection, sampling)
runs exactly as it would against the game. It proves the code, not the layout: whether the
structures match a real AC is checked separately in the live verification.
"""

from __future__ import annotations

import math
import time
from typing import Callable, Iterable, Optional

from recorder.shm_layout import (
    AcSessionType,
    AcStatus,
    SPageFileGraphic,
    SPageFilePhysics,
    SPageFileStatic,
    set_wstr,
)

SCENARIOS = ("practice", "race", "qualify", "restart", "exit")


class SimulatedBackend:
    """MemoryBackend that drives a car around a circular track on a lap timer."""

    def __init__(
        self,
        scenario: str = "practice",
        *,
        clock: Callable[[], float] = time.monotonic,
        lap_time_s: float = 40.0,
        track_length_m: float = 3000.0,
        restart_after_s: Optional[float] = None,
        exit_after_s: Optional[float] = None,
        start_offset_s: float = 0.0,
        pit_exit_s: float = 3.0,
        pit_laps: Iterable[int] = (),
        cut_laps: Iterable[int] = (),
    ) -> None:
        """start_offset_s: the recorder connects this long after the session started (the game's
        lap timer is already running, as when recording starts a moment late or mid-lap).
        pit_exit_s: seconds in the pit lane at the start (out-lap).
        pit_laps / cut_laps: completed-lap counters during which the car is in the pit lane /
        runs wide (4 tyres out) mid-lap."""
        if scenario not in SCENARIOS:
            raise ValueError(f"unknown scenario {scenario!r}; choose from {SCENARIOS}")
        self.session_type = {
            "race": AcSessionType.RACE,
            "qualify": AcSessionType.QUALIFY,
        }.get(scenario, AcSessionType.PRACTICE)
        if scenario == "restart" and restart_after_s is None:
            restart_after_s = lap_time_s * 1.5
        if scenario == "exit" and exit_after_s is None:
            exit_after_s = 10.0
        self.status = AcStatus.LIVE
        self.lap_time_s = lap_time_s
        self.track_length_m = track_length_m
        self.restart_after_s = restart_after_s
        self.exit_after_s = exit_after_s
        self.start_offset_s = start_offset_s
        self.pit_exit_s = pit_exit_s
        self.pit_laps = set(pit_laps)
        self.cut_laps = set(cut_laps)
        self._clock = clock
        self._t0: Optional[float] = None
        self._open = False
        self._physics_packet = 0
        self._graphics_packet = 0

    # -- MemoryBackend ------------------------------------------------------------------------

    def open(self) -> bool:
        if self._gone():
            return False
        if self._t0 is None:
            self._t0 = self._clock()
        self._open = True
        return True

    def close(self) -> None:
        self._open = False

    def read(self, page: str) -> Optional[bytes]:
        if not self._open or self._gone():
            return None
        t = self._session_time()
        if page == "physics":
            self._physics_packet += 1
            struct = self._physics(t)
        elif page == "graphics":
            self._graphics_packet += 1
            struct = self._graphics(t)
        else:
            struct = self._static()
        return bytes(struct)

    # -- model --------------------------------------------------------------------------------

    def _elapsed(self) -> float:
        return 0.0 if self._t0 is None else self._clock() - self._t0

    def _gone(self) -> bool:
        return self.exit_after_s is not None and self._elapsed() >= self.exit_after_s

    def _session_time(self) -> float:
        t = self._elapsed()
        if self.restart_after_s is not None and t >= self.restart_after_s:
            return t - self.restart_after_s
        return t + self.start_offset_s

    def _static(self) -> SPageFileStatic:
        s = SPageFileStatic()
        set_wstr(s.smVersion, "1.7")
        set_wstr(s.acVersion, "1.16.4")
        set_wstr(s.carModel, "sim_formula")
        set_wstr(s.track, "sim_ring")
        set_wstr(s.trackConfiguration, "grand_prix")
        s.numberOfSessions = 1
        s.numCars = 1
        s.sectorCount = 3
        s.maxRpm = 12000
        s.maxFuel = 100.0
        s.trackSPlineLength = self.track_length_m
        return s

    def _position(self, t: float) -> tuple[int, float, float]:
        """(completed laps, fraction of the lap, game lap timer in s) at session time t."""
        laps = int(t // self.lap_time_s)
        frac = (t % self.lap_time_s) / self.lap_time_s
        return laps, frac, t % self.lap_time_s

    def _sector_time_ms(self, index: int) -> int:
        third = self.lap_time_s * 1000 / 3
        return int(third + (index - 1) * 500)  # 3 distinct sector times adding up to the lap

    def _graphics(self, t: float) -> SPageFileGraphic:
        g = SPageFileGraphic()
        laps, frac, timer = self._position(t)
        radius = self.track_length_m / (2 * math.pi)
        g.packetId = self._graphics_packet
        g.status = int(self.status)
        g.session = int(self.session_type)
        g.completedLaps = laps
        g.iCurrentTime = int(timer * 1000)
        g.iLastTime = int(self.lap_time_s * 1000) if laps else 0
        g.iBestTime = g.iLastTime
        g.distanceTraveled = float(t / self.lap_time_s * self.track_length_m)
        g.isInPit = 0
        g.isInPitLane = 1 if (t < self.pit_exit_s or laps in self.pit_laps) else 0
        g.currentSectorIndex = sector = min(2, int(frac * 3))
        if sector > 0:
            g.lastSectorTime = self._sector_time_ms(sector - 1)
        elif laps > 0:
            g.lastSectorTime = self._sector_time_ms(2)
        g.numberOfLaps = 0
        g.normalizedCarPosition = frac
        g.carCoordinates[0] = radius * math.cos(2 * math.pi * frac)
        g.carCoordinates[1] = 0.0
        g.carCoordinates[2] = radius * math.sin(2 * math.pi * frac)
        return g

    def _physics(self, t: float) -> SPageFilePhysics:
        p = SPageFilePhysics()
        laps, frac, _ = self._position(t)
        wave = math.sin(2 * math.pi * 3 * frac)
        speed = 160.0 + 90.0 * wave
        p.packetId = self._physics_packet
        p.speedKmh = speed
        p.rpms = int(6000 + 4000 * (speed - 70) / 180)
        p.gear = 2 + max(0, min(6, int(speed / 45)))  # AC raw: 2 = first gear
        p.gas = max(0.0, min(1.0, 0.5 + 0.5 * wave))
        p.brake = max(0.0, min(1.0, -wave))
        p.steerAngle = 0.4 * math.sin(2 * math.pi * 5 * frac)
        p.fuel = max(0.0, 40.0 - 0.02 * t)
        p.velocity[2] = speed / 3.6
        for i in range(4):
            p.wheelAngularSpeed[i] = speed / 3.6 / 0.33
            p.wheelLoad[i] = 2500.0 + 300.0 * wave * (1 if i < 2 else -1)
            p.wheelsPressure[i] = 26.5
            p.tyreCoreTemperature[i] = 80.0 + 5.0 * frac + i
            p.suspensionTravel[i] = 0.03 + 0.005 * wave
            p.tyreWear[i] = 100.0 - 0.01 * t
        p.accG[0] = 1.5 * math.sin(2 * math.pi * 5 * frac)
        p.accG[2] = 0.8 * wave
        p.numberOfTyresOut = 4 if (laps in self.cut_laps and 0.4 <= frac <= 0.45) else 0
        return p
