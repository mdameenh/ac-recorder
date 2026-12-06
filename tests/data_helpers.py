"""Helpers that build realistic recorded data for persistence and validation tests."""

from __future__ import annotations

import json
from pathlib import Path

from recorder.config import Config
from recorder.lap_detector import REQUIRED_CHANNELS, LapDetector
from recorder.recording import LapRecorder
from recorder.session_detector import EventKind, SessionEvent, SessionInfo
from recorder.telemetry_sampler import Sample

from stream import Stream, drive, feed

LAP = 90_000
TICKS_PER_LAP = LAP // 50
CHANNELS = list(REQUIRED_CHANNELS) + ["speed_kmh"]


def make_info(
    category="practice",
    session_id="20261128T120000Z-abc123",
    track="spa",
    layout=None,
    car="rss_formula_hybrid_2026",
    started_at="2026-11-28T12:00:00+00:00",
) -> SessionInfo:
    return SessionInfo(
        session_id=session_id, category=category,
        raw_type=0 if category == "practice" else 2,
        raw_type_name="PRACTICE" if category == "practice" else "RACE",
        track=track, layout=layout, car=car, started_at=started_at,
        sm_version="1.7", ac_version="1.16.4", track_length_m=6943.57, penalties_enabled=True,
    )


def kept_results(n: int = 2, lap_ms: int = LAP):
    """n kept LapResults from a synthetic stream."""
    s = Stream(lap_ms)
    results = feed(LapDetector(Config()), drive(s, (n + 1) * (lap_ms // 50) + 10))
    kept = [r for r in results if r.kept]
    assert len(kept) >= n
    return kept[:n]


def record_stream(root: Path, info: SessionInfo, ticks: int, *, stream=None, config=None,
                  close=True, results=None, date_tz=None) -> LapRecorder:
    """Run a synthetic stream through LapRecorder, writing real files under root."""
    config = config or Config()
    recorder = LapRecorder(
        config, root, CHANNELS, date_tz=date_tz,
        on_result=(lambda r, p, s: results.append((r, p))) if results is not None else None,
    )
    recorder.on_event(SessionEvent(EventKind.SESSION_STARTED, info))
    stream = stream or Stream(LAP)
    for values in drive(stream, ticks):
        recorder.on_sample(Sample(values, 0, 0), info)
    if close:
        recorder.on_event(SessionEvent(EventKind.SESSION_ENDED, info, reason="status_off"))
    return recorder


def session_dirs(root: Path) -> list[Path]:
    return sorted(p.parent for p in Path(root).rglob("session.json"))


def lap_files(session_dir: Path) -> list[Path]:
    return sorted(session_dir.glob("lap_*.json"))


def load(path: Path):
    return json.loads(Path(path).read_text(encoding="utf-8"))
