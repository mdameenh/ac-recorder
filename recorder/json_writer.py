"""R-04/R-05: lap and session JSON files on disk.

Layout:  <data_dir>/<practice|race>/YYYY-MM-DD/<track[__layout]>/session_<session_id>/
             session.json      written when the session starts, updated after every lap, closed at the end
             lap_001.json ...  one file per KEPT lap, numbered in the order they were saved

Integrity rules
* Every file is written to a temporary file in the same directory, fsynced, then moved into place
  atomically, so a crash can never leave a half-written file under its final name.
* Lap files are created without overwriting: if the name exists the next number is used.
* session.json is the one file we own and update; it is replaced atomically.
* Stale ``.*.tmp`` files left by a crash are swept at start-up (sweep_stale_temp_files).
* Nothing here stores absolute paths or the player's name.

Lap file format (schema/lap.schema.json): per-lap column-oriented rows, ``columns`` names the
entries of each row in ``samples``. This is about half the size of one object per sample.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from recorder.lap_detector import LapResult
from recorder.session_detector import SessionInfo

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
POLICY_NAME = "heuristic_v1"
MAX_DISCARDED_LISTED = 500

# Sample keys that are folded into the lap block / other columns rather than repeated per row.
NOT_COLUMNS = {
    "elapsed_ms",  # session clock; laps use the game's lap timer as elapsed_ms instead
    "lap_time_ms",
    "track_distance_m",
    "lap_count",
    "in_pit",
    "in_pit_lane",
    "last_lap_time_ms",
    "best_lap_time_ms",
}
_RESERVED_NAMES = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {
    f"lpt{i}" for i in range(1, 10)
}


# -- names ------------------------------------------------------------------------------------


def sanitize_component(text: Optional[str], fallback: str = "unknown", max_len: int = 60) -> str:
    """A safe single path component: [A-Za-z0-9._-], no leading/trailing dots, not a Windows device."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (text or "").strip())
    cleaned = cleaned[:max_len].strip("._-")
    if not cleaned:
        return fallback
    if cleaned.split(".")[0].lower() in _RESERVED_NAMES:
        cleaned = "_" + cleaned
    return cleaned


def track_layout_dirname(track: str, layout: Optional[str]) -> str:
    base = sanitize_component(track)
    return f"{base}__{sanitize_component(layout)}" if layout else base


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# -- files ------------------------------------------------------------------------------------


def _write_temp(path: Path, data: bytes) -> Path:
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def write_new_file(path: Path, data: bytes) -> None:
    """Create ``path`` atomically with ``data``; raises FileExistsError instead of overwriting."""
    tmp = _write_temp(path, data)
    try:
        try:
            os.link(tmp, path)  # atomic and refuses to replace an existing file
        except FileExistsError:
            raise
        except OSError:  # file system without hard links: best-effort fallback
            if path.exists():
                raise FileExistsError(str(path))
            os.rename(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def replace_file(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` (used only for the session.json we own)."""
    tmp = _write_temp(path, data)
    try:
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def sweep_stale_temp_files(root: Path) -> int:
    """Delete leftovers of interrupted writes; returns how many were removed."""
    removed = 0
    if not root.is_dir():
        return 0
    for path in root.rglob(".*.tmp"):
        try:
            path.unlink()
            removed += 1
        except OSError:
            log.warning("could not remove stale temp file %s", path)
    return removed


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), allow_nan=False)


def dumps_lap(doc: Mapping[str, Any]) -> bytes:
    """Compact JSON with one sample row per line (readable, diff-friendly, strict JSON)."""
    head = {k: v for k, v in doc.items() if k != "samples"}
    rows = ",\n".join(_dumps(row) for row in doc["samples"])
    return (_dumps(head)[:-1] + ',"samples":[\n' + rows + "\n]}\n").encode("utf-8")


def dumps_session(doc: Mapping[str, Any]) -> bytes:
    return (json.dumps(doc, indent=2, allow_nan=False) + "\n").encode("utf-8")


# -- documents --------------------------------------------------------------------------------


def session_block(info: SessionInfo) -> dict[str, Any]:
    return {
        "session_id": info.session_id,
        "type": info.category,
        "track": info.track,
        "layout": info.layout,
        "car": info.car,
        "started_at": info.started_at,
    }


def lap_id_for(info: SessionInfo, result: LapResult) -> str:
    return f"{info.session_id}-r{result.run}-l{result.number}"


def build_lap_document(
    info: SessionInfo, result: LapResult, *, completed_at: Optional[str] = None
) -> dict[str, Any]:
    if not result.kept or not result.samples or result.lap_time_ms is None:
        raise ValueError("only kept laps with samples and a lap time can be written")
    keys = [k for k in result.samples[0] if k not in NOT_COLUMNS]
    columns = ["elapsed_ms", "distance_m", *keys]
    rows = [[s["lap_time_ms"], s.get("track_distance_m"), *(s.get(k) for k in keys)]
            for s in result.samples]
    return {
        "schema_version": SCHEMA_VERSION,
        "session": session_block(info),
        "lap": {
            "lap_id": lap_id_for(info, result),
            "number": result.number,
            "run": result.run,
            "lap_time_ms": result.lap_time_ms,
            "sector_times_ms": result.sector_times_ms,
            "sample_count": len(rows),
            "completed_at": completed_at or utc_now_iso(),
            "validity": {
                "game_flag": None,  # AC exposes no validity flag; see policy
                "policy": POLICY_NAME,
                "max_tyres_out": result.evidence.get("max_tyres_out"),
                "penalty_added_s": result.evidence.get("penalty_added_s"),
                "game_best_improved": result.evidence.get("game_best_improved"),
            },
            "quality": result.evidence.get("quality"),
        },
        "columns": columns,
        "samples": rows,
    }


class SessionStore:
    """Owns one session directory."""

    def __init__(
        self,
        root: Path,
        info: SessionInfo,
        *,
        recorder_meta: Mapping[str, Any],
        columns_units: Optional[Mapping[str, str]] = None,
        date_tz: Optional[tzinfo] = None,
        clock: Callable[[], str] = utc_now_iso,
    ) -> None:
        if not info.category:
            raise ValueError("only practice/race sessions are stored")
        self._info = info
        self._meta = dict(recorder_meta)
        self._units = dict(columns_units or {})
        self._clock = clock
        started = datetime.fromisoformat(info.started_at)
        local_date = started.astimezone(date_tz)  # None = this computer's time zone
        self.dir = (
            Path(root)
            / info.category
            / f"{local_date:%Y-%m-%d}"
            / track_layout_dirname(info.track, info.layout)
            / f"session_{sanitize_component(info.session_id)}"
        )
        self._next_index = 1
        self._kept: list[dict[str, Any]] = []
        self._discarded: list[dict[str, Any]] = []
        self._discarded_total = 0
        self._restarts = 0
        self._status = "recording"
        self._ended_at: Optional[str] = None
        self._end_reason: Optional[str] = None
        self._begun = False

    @property
    def session_path(self) -> Path:
        return self.dir / "session.json"

    @property
    def kept_count(self) -> int:
        return len(self._kept)

    @property
    def discarded_count(self) -> int:
        return self._discarded_total

    def begin(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=False)  # session ids are unique: never reuse a dir
        self._begun = True
        self._write_session()

    def save_lap(self, result: LapResult) -> Path:
        doc = build_lap_document(self._info, result, completed_at=self._clock())
        data = dumps_lap(doc)
        while True:
            path = self.dir / f"lap_{self._next_index:03d}.json"
            try:
                write_new_file(path, data)
                break
            except FileExistsError:
                self._next_index += 1
                if self._next_index > 100_000:  # pragma: no cover - sanity stop
                    raise
        self._next_index += 1
        self._kept.append(
            {
                "file": path.name,
                "lap_id": doc["lap"]["lap_id"],
                "number": result.number,
                "run": result.run,
                "lap_time_ms": result.lap_time_ms,
            }
        )
        self._write_session()
        return path

    def note_discard(self, result: LapResult) -> None:
        self._discarded_total += 1
        if len(self._discarded) < MAX_DISCARDED_LISTED:
            self._discarded.append(
                {
                    "number": result.number,
                    "run": result.run,
                    "reason": result.reason,
                    "lap_time_ms": result.lap_time_ms,
                    "detail": result.detail,
                }
            )
        self._write_session()

    def note_restart(self) -> None:
        self._restarts += 1
        self._write_session()

    def end(self, reason: str) -> bool:
        """Close the session. A session in which nothing happened (no laps, no discards, no
        restarts) leaves no folder behind; returns True if the folder was removed."""
        if self._begun and not (self._kept or self._discarded_total or self._restarts):
            return self._remove_empty()
        self._status = "complete"
        self._ended_at = self._clock()
        self._end_reason = reason
        self._write_session()
        return False

    def _remove_empty(self) -> bool:
        try:
            self.session_path.unlink(missing_ok=True)
            self.dir.rmdir()
        except OSError:  # something else is in there: keep the folder
            log.warning("could not remove the empty session folder %s", self.dir)
            return False
        log.info("session %s had no laps; folder removed", self._info.session_id)
        parent = self.dir.parent
        for _ in range(3):  # track, date, type folders, only while empty
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return True

    def _write_session(self) -> None:
        if not self._begun:
            return
        doc = {
            "schema_version": SCHEMA_VERSION,
            "session": session_block(self._info),
            "source": {
                "raw_session_type": self._info.raw_type,
                "raw_session_type_name": self._info.raw_type_name,
                "sm_version": self._info.sm_version,
                "ac_version": self._info.ac_version,
                "track_length_m": self._info.track_length_m,
                "penalties_enabled": self._info.penalties_enabled,
            },
            "recorder": self._meta,
            "units": self._units,
            "status": self._status,
            "ended_at": self._ended_at,
            "end_reason": self._end_reason,
            "restarts": self._restarts,
            "laps": self._kept,
            "discarded": self._discarded,
            "discarded_total": self._discarded_total,
        }
        replace_file(self.session_path, dumps_session(doc))
