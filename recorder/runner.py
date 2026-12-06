"""The recorder main loop: poll, detect session changes, sample at a steady rate.

Timing is drift-corrected: each tick is scheduled from the previous *scheduled* time rather than
from when the previous tick finished, so the average rate holds even when single ticks run late.
If the loop falls more than one whole period behind, it skips ahead (counted in skipped_ticks)
instead of firing a burst of catch-up samples.
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from recorder.ac_shared_memory import AcConnection, AcPages
from recorder.config import Config
from recorder.session_detector import EventKind, SessionDetector, SessionEvent, SessionInfo
from recorder.telemetry_sampler import Sample, SamplerStats, TelemetrySampler

log = logging.getLogger(__name__)

EventHook = Callable[[SessionEvent], None]
SampleHook = Callable[[Sample, SessionInfo], None]
TickHook = Callable[[Optional[AcPages], SessionDetector], None]


class Runner:
    def __init__(
        self,
        connection: AcConnection,
        detector: SessionDetector,
        config: Config,
        *,
        sampler: Optional[TelemetrySampler] = None,
        period_s: Optional[float] = None,
        on_event: Optional[EventHook] = None,
        on_sample: Optional[SampleHook] = None,
        on_tick: Optional[TickHook] = None,
        clock: Callable[[], float] = time.perf_counter,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._connection = connection
        self._detector = detector
        self._sampler = sampler
        self._period = period_s if period_s is not None else config.sample_period_s
        self._on_event = on_event
        self._on_sample = on_sample
        self._on_tick = on_tick
        self._clock = clock
        self._sleep = sleep
        self.stats = SamplerStats()

    def run(
        self,
        *,
        max_seconds: Optional[float] = None,
        stop: Optional[Callable[[], bool]] = None,
    ) -> SamplerStats:
        clock, period = self._clock, self._period
        start = clock()
        cpu_start = time.process_time()
        next_tick = start
        session_t0: Optional[float] = None
        log.info("loop started (period %.1f ms)", period * 1000)
        try:
            while not (stop and stop()):
                now = clock()
                if max_seconds is not None and now - start >= max_seconds:
                    break
                if now < next_tick:
                    self._sleep(min(next_tick - now, period))
                    continue

                pages = self._connection.poll()
                t_read = clock()
                for event in self._detector.update(pages):
                    if event.kind in (EventKind.SESSION_STARTED, EventKind.SESSION_RESTARTED):
                        session_t0 = t_read
                        self.stats.break_sequence()
                    if event.kind == EventKind.SESSION_STARTED and pages is not None:
                        for warning in pages.layout_warnings():
                            log.warning("layout check: %s", warning)
                    if self._on_event:
                        self._on_event(event)
                if self._on_tick:
                    self._on_tick(pages, self._detector)

                if (
                    self._sampler is not None
                    and pages is not None
                    and self._detector.recording_allowed
                ):
                    if session_t0 is None:
                        session_t0 = t_read
                    sample = self._sampler.sample(pages, (t_read - session_t0) * 1000.0)
                    self.stats.record(sample, t_read)
                    info = self._detector.info
                    if self._on_sample and info is not None:
                        self._on_sample(sample, info)
                else:
                    self.stats.break_sequence()  # not sampling: do not compare across the gap

                next_tick += period
                behind = clock() - next_tick
                if behind > period:
                    skipped = int(behind // period)
                    next_tick += skipped * period
                    self.stats.skipped_ticks += skipped
                    log.warning("loop fell behind; skipped %d tick(s)", skipped)
        finally:
            self.stats.wall_seconds = clock() - start
            self.stats.cpu_seconds = time.process_time() - cpu_start
            log.info("loop stopped after %.1f s", self.stats.wall_seconds)
        return self.stats
