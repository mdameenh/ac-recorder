"""Glue: session events and samples in, lap files out.

Never raises into the recording loop: a failed write is logged, counted and reported through
``on_result`` (saved=False) so one full disk or locked folder cannot stop the telemetry loop.
"""

from __future__ import annotations

import logging
from datetime import tzinfo
from pathlib import Path
from typing import Callable, Iterable, Optional

from recorder import __version__
from recorder.channels import ALL_CHANNELS
from recorder.config import Config
from recorder.json_writer import NOT_COLUMNS, POLICY_NAME, SessionStore
from recorder.lap_detector import LapDetector, LapResult, missing_required_channels
from recorder.session_detector import EventKind, SessionEvent, SessionInfo
from recorder.telemetry_sampler import Sample

log = logging.getLogger(__name__)

ResultHook = Callable[[LapResult, Optional[Path], Optional[SessionStore]], None]
_END_REASONS = {"game_disconnected": "game_disconnected"}


def column_units(column_names: Iterable[str]) -> dict[str, str]:
    units = {"elapsed_ms": "ms", "distance_m": "m"}
    units.update({ch.name: ch.unit for ch in ALL_CHANNELS})
    return {name: units[name] for name in column_names if name in units}


class LapRecorder:
    def __init__(
        self,
        config: Config,
        data_dir: Path | str,
        channel_names: Iterable[str],
        *,
        on_result: Optional[ResultHook] = None,
        date_tz: Optional[tzinfo] = None,
    ) -> None:
        names = list(channel_names)
        missing = missing_required_channels(names)
        if missing:
            raise ValueError(
                "lap recording needs the core, position and lap channel groups; missing: "
                + ", ".join(missing)
            )
        self._config = config
        self._root = Path(data_dir)
        self._names = names
        self._on_result = on_result
        self._date_tz = date_tz
        self._detector: Optional[LapDetector] = None
        self._store: Optional[SessionStore] = None
        self.kept = 0
        self.discarded = 0
        self.write_errors = 0

    # -- hooks for the Runner ----------------------------------------------------------------

    def on_event(self, event: SessionEvent) -> None:
        if event.kind == EventKind.SESSION_STARTED and event.info is not None:
            self._end_session("new_session")
            self._begin_session(event.info)
        elif event.kind == EventKind.SESSION_RESTARTED:
            if self._detector is not None:
                self._handle(self._detector.reset("session_restart", new_run=True))
            if self._store is not None:
                self._safely(self._store.note_restart, "update session.json")
        elif event.kind == EventKind.SESSION_ENDED:
            self._end_session(_END_REASONS.get(event.reason or "", "session_ended"))

    def on_sample(self, sample: Sample, info: SessionInfo) -> None:
        if self._detector is None:
            return
        self._handle(self._detector.observe(sample.values))

    def close(self) -> None:
        """Recorder stopping (Ctrl+C): account for the lap in progress and close the session."""
        self._end_session("recorder_stopped", reset_reason="session_ended")

    # -- internals ---------------------------------------------------------------------------

    def _begin_session(self, info: SessionInfo) -> None:
        self._detector = LapDetector(self._config)
        meta = {
            "version": __version__,
            "sample_rate_hz": self._config.sample_rate_hz,
            "channel_groups": list(self._config.channel_groups),
            "lap_policy": {
                "name": POLICY_NAME,
                "min_lap_time_ms": self._config.min_lap_time_ms,
                "max_tyres_out": self._config.max_tyres_out,
                "max_start_offset_ms": self._config.max_start_offset_ms,
            },
        }
        try:
            store = SessionStore(
                self._root, info, recorder_meta=meta,
                columns_units=column_units(self._column_names()), date_tz=self._date_tz,
            )
            store.begin()
            self._store = store
            log.info("recording session %s to %s", info.session_id, store.dir)
        except Exception:
            self._store = None
            self.write_errors += 1
            log.exception("cannot create the session folder; laps of this session will NOT be saved")

    def _column_names(self) -> list[str]:
        return ["elapsed_ms", "distance_m"] + [n for n in self._names if n not in NOT_COLUMNS]

    def _end_session(self, end_reason: str, reset_reason: Optional[str] = None) -> None:
        if self._detector is not None:
            self._handle(self._detector.reset(reset_reason or end_reason))
        if self._store is not None:
            self._safely(lambda: self._store.end(end_reason), "close session.json")
        self._detector = None
        self._store = None

    def _handle(self, results: list[LapResult]) -> None:
        for result in results:
            path: Optional[Path] = None
            if result.kept:
                path = self._save(result)
            else:
                self.discarded += 1
                if self._store is not None:
                    self._safely(lambda r=result: self._store.note_discard(r), "update session.json")
            log.info("session lap: %s", result.describe())
            if self._on_result:
                self._on_result(result, path, self._store)

    def _save(self, result: LapResult) -> Optional[Path]:
        if self._store is None:
            self.write_errors += 1
            log.error("lap %s kept but NOT saved: no session folder", result.number)
            return None
        try:
            path = self._store.save_lap(result)
        except Exception:
            self.write_errors += 1
            log.exception("failed to save lap %s", result.number)
            return None
        self.kept += 1
        return path

    def _safely(self, action: Callable[[], None], what: str) -> None:
        try:
            action()
        except Exception:
            self.write_errors += 1
            log.exception("failed to %s", what)
