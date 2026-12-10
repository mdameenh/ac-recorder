"""Recording as a background service: start, pause, resume and report a one-line status.

This is the part of the tray application that has no user interface, so it can be tested without
one. It runs exactly what ``record`` runs (connection, session detector, sampler, lap recorder)
on a worker thread, and keeps a small status object that a UI can poll.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from recorder.ac_shared_memory import AcConnection, AcPages, MemoryBackend, WindowsBackend
from recorder.channels import build_channels
from recorder.config import Config
from recorder.json_writer import sweep_stale_temp_files
from recorder.lap_detector import LapResult, format_lap_time
from recorder.recording import LapRecorder
from recorder.runner import Runner
from recorder.session_detector import SessionDetector, SessionInfo
from recorder.telemetry_sampler import TelemetrySampler

log = logging.getLogger(__name__)

# States, in the order a UI would colour them.
PAUSED = "paused"  # the user stopped recording
WAITING = "waiting"  # recording is on, the game is not running
IDLE = "idle"  # the game runs, but there is no Practice or Race session to record
RECORDING = "recording"
PROBLEM = "problem"  # a lap could not be written, or the loop crashed


@dataclass(frozen=True)
class Status:
    state: str
    text: str  # first line: what the recorder is doing
    detail: str  # second line: lap counts and the last lap
    kept: int = 0
    discarded: int = 0
    write_errors: int = 0


def pretty(name: Optional[str]) -> str:
    """'ks_nordschleife' -> 'Ks Nordschleife' (good enough for a menu line)."""
    return (name or "").replace("_", " ").strip().title()


def describe(
    *, running: bool, pages_present: bool, info: Optional[SessionInfo], recording_allowed: bool,
    kept: int, discarded: int, write_errors: int, last_lap: str, error: Optional[str],
) -> Status:
    """Pure function: the status line for a combination of facts (tested directly)."""
    counts = f"{kept} saved, {discarded} discarded"
    detail = counts + (f" · last: {last_lap}" if last_lap else "")
    common = dict(kept=kept, discarded=discarded, write_errors=write_errors)
    if error:
        return Status(PROBLEM, f"Stopped by an error: {error}", detail, **common)
    if not running:
        return Status(PAUSED, "Recording paused", detail, **common)
    if write_errors:
        return Status(PROBLEM, f"{write_errors} lap(s) could not be saved: see the log", detail, **common)
    if not pages_present:
        return Status(WAITING, "Waiting for Assetto Corsa", detail, **common)
    if info is None or not recording_allowed or info.category is None:
        what = "no Practice or Race session" if info is None or info.category is None else "session paused"
        return Status(IDLE, f"Assetto Corsa is running: {what}", detail, **common)
    where = pretty(info.track) + (f" · {pretty(info.layout)}" if info.layout else "")
    return Status(RECORDING, f"Recording {info.category.title()} · {where}", detail, **common)


class RecorderService:
    def __init__(
        self,
        config: Config,
        data_dir: Path | str,
        *,
        backend_factory: Callable[[], MemoryBackend] = WindowsBackend,
    ) -> None:
        self._config = config
        self._data_dir = Path(data_dir)
        self._backend_factory = backend_factory
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._pages_present = False
        self._info: Optional[SessionInfo] = None
        self._allowed = False
        self._last_lap = ""
        self._error: Optional[str] = None
        self.kept = 0
        self.discarded = 0
        self.write_errors = 0

    # -- control -----------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Start recording (no-op if already running)."""
        if self.running:
            return
        self._stop.clear()
        with self._lock:
            self._error = None
        self._thread = threading.Thread(target=self._run, name="recorder", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Stop recording and wait for the loop to finish (the open session is closed cleanly)."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                log.warning("recorder loop did not stop within %.0f s", timeout)
        with self._lock:
            self._pages_present = False
            self._info = None
            self._allowed = False

    def toggle(self) -> None:
        if self.running:
            self.stop()
        else:
            self.start()

    def status(self) -> Status:
        with self._lock:
            return describe(
                running=self.running, pages_present=self._pages_present, info=self._info,
                recording_allowed=self._allowed, kept=self.kept, discarded=self.discarded,
                write_errors=self.write_errors, last_lap=self._last_lap, error=self._error,
            )

    # -- the worker thread -------------------------------------------------------------------

    def _on_result(self, result: LapResult, path: Optional[Path], store) -> None:
        when = f"lap {result.number} {format_lap_time(result.lap_time_ms)}"
        with self._lock:
            if result.kept and path is not None:
                self._last_lap = f"{when} saved"
            elif result.kept:
                self._last_lap = f"{when} NOT saved"
            else:
                self._last_lap = f"{when} discarded ({result.reason})"
            self.kept += 1 if result.kept and path is not None else 0
            self.discarded += 0 if result.kept else 1
            self.write_errors += 1 if result.kept and path is None else 0

    def _on_tick(self, pages: Optional[AcPages], detector: SessionDetector) -> None:
        with self._lock:
            self._pages_present = pages is not None
            self._info = detector.info
            self._allowed = detector.recording_allowed

    def _run(self) -> None:
        connection = recorder = None
        try:
            sampler = TelemetrySampler(build_channels(self._config.channel_groups))
            recorder = LapRecorder(self._config, self._data_dir, sampler.channel_names,
                                   on_result=self._on_result)
            removed = sweep_stale_temp_files(self._data_dir)
            if removed:
                log.info("removed %d stale temporary file(s) from an interrupted write", removed)
            connection = AcConnection(
                self._backend_factory(),
                reconnect_interval_s=self._config.reconnect_interval_s,
                stale_timeout_s=self._config.stale_timeout_s,
            )
            runner = Runner(
                connection, SessionDetector(self._config), self._config, sampler=sampler,
                on_event=recorder.on_event, on_sample=recorder.on_sample, on_tick=self._on_tick,
            )
            log.info("recording to %s at %g Hz", self._data_dir.resolve(), self._config.sample_rate_hz)
            runner.run(stop=self._stop.is_set)
        except Exception as exc:  # the tray must survive and say what happened
            log.exception("recorder stopped by an error")
            with self._lock:
                self._error = f"{type(exc).__name__}: {exc}"
        finally:
            for closer in (recorder and recorder.close, connection and connection.close):
                if closer is None:
                    continue
                try:
                    closer()
                except Exception:
                    log.exception("error while closing the recorder")
