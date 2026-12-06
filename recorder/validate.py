"""R4/R5: validate a data directory and print a per-session lap table to compare with the game.

Checks (errors unless marked warning)
  files        every session.json / lap_*.json parses as strict JSON and matches its schema
  structure    <type>/YYYY-MM-DD/<track[__layout]>/session_<id>/ matches the session's own metadata
  consistency  session.json lists exactly the lap files on disk, with the same ids and times;
               lap files repeat the session block; lap ids are unique across the whole tree
  samples      rows are as long as ``columns``; elapsed_ms never goes backwards (repeats are fine:
               the game's timer can update slower than the sampling) and ends at
               the lap time; sample_count matches
  warnings     sessions still marked "recording" (recorder killed or still running), stray temp
               files, practice/race files with different columns, sector times that neither add up
               to the lap time nor look cumulative
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from recorder.json_writer import sanitize_component, track_layout_dirname
from recorder.lap_detector import format_lap_time

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schema"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_END_TOLERANCE_MS = 1000


@dataclass
class Issue:
    level: str  # "error" | "warning"
    where: str
    message: str


@dataclass
class SessionSummary:
    path: Path
    type: str
    date: str
    track: str
    layout: Optional[str]
    car: str
    status: str
    kept: list[dict[str, Any]] = field(default_factory=list)
    discarded: list[dict[str, Any]] = field(default_factory=list)
    restarts: int = 0
    samples: dict[str, int] = field(default_factory=dict)  # file -> sample count
    sector_note: str = ""


@dataclass
class Report:
    issues: list[Issue] = field(default_factory=list)
    sessions: list[SessionSummary] = field(default_factory=list)
    lap_files: int = 0

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.level == "warning"]

    def error(self, where: Path | str, message: str) -> None:
        self.issues.append(Issue("error", str(where), message))

    def warn(self, where: Path | str, message: str) -> None:
        self.issues.append(Issue("warning", str(where), message))


def _strict_load(path: Path) -> Any:
    def reject(constant: str):
        raise ValueError(f"non-standard JSON constant {constant}")

    return json.loads(path.read_text(encoding="utf-8"), parse_constant=reject)


def _validators():
    try:
        import jsonschema
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "the validate command needs the 'jsonschema' package: "
            "pip install -r requirements-dev.txt"
        ) from exc
    out = {}
    for name in ("lap", "session"):
        schema = json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text(encoding="utf-8"))
        cls = jsonschema.validators.validator_for(schema)
        cls.check_schema(schema)
        out[name] = cls(schema)
    return out


def _schema_errors(validator, doc: Any) -> list[str]:
    errors = sorted(validator.iter_errors(doc), key=lambda e: list(e.absolute_path))
    return [
        f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message[:160]}"
        for e in errors[:5]
    ]


def validate_tree(root: Path | str) -> Report:
    root = Path(root)
    report = Report()
    if not root.is_dir():
        report.error(root, "data directory does not exist")
        return report
    validators = _validators()
    seen_lap_ids: dict[str, Path] = {}
    columns_by_type: dict[str, set[tuple[str, ...]]] = {}

    for tmp in sorted(root.rglob(".*.tmp")):
        report.warn(tmp, "stale temporary file from an interrupted write (the recorder removes it at start-up)")

    for session_path in sorted(root.rglob("session.json")):
        summary = _check_session(root, session_path, validators, report)
        if summary is None:
            continue
        report.sessions.append(summary)
        _check_laps(session_path.parent, summary, validators, report, seen_lap_ids, columns_by_type)

    types = {t: cols for t, cols in columns_by_type.items() if cols}
    if len(types) > 1:
        sets = list(types.values())
        if any(s != sets[0] for s in sets[1:]):
            report.warn(root, "practice and race lap files do not all use the same columns")
    elif any(len(cols) > 1 for cols in types.values()):
        report.warn(root, "lap files of one session type use different column sets "
                          "(recorded with different channel groups?)")
    return report


def _check_session(
    root: Path, path: Path, validators, report: Report
) -> Optional[SessionSummary]:
    try:
        doc = _strict_load(path)
    except (OSError, ValueError) as exc:
        report.error(path, f"cannot read: {exc}")
        return None
    problems = _schema_errors(validators["session"], doc)
    for problem in problems:
        report.error(path, f"schema: {problem}")
    if problems:
        return None

    s = doc["session"]
    expected_dir = (
        f"{s['type']}/<date>/{track_layout_dirname(s['track'], s['layout'])}/"
        f"session_{sanitize_component(s['session_id'])}"
    )
    parts = path.parent.relative_to(root).parts
    date = parts[1] if len(parts) == 4 else ""
    if len(parts) != 4:
        report.error(path, f"expected <type>/<date>/<track>/<session>/ under the data dir, found {'/'.join(parts)}")
    else:
        if parts[0] != s["type"]:
            report.error(path, f"folder '{parts[0]}' does not match session type '{s['type']}' (expected {expected_dir})")
        if not _DATE_RE.match(parts[1]):
            report.error(path, f"date folder '{parts[1]}' is not YYYY-MM-DD")
        if parts[2] != track_layout_dirname(s["track"], s["layout"]):
            report.error(path, f"track folder '{parts[2]}' does not match the session metadata")
        if parts[3] != f"session_{sanitize_component(s['session_id'])}":
            report.error(path, f"session folder '{parts[3]}' does not match session id {s['session_id']}")
    try:
        datetime.fromisoformat(s["started_at"])
    except ValueError:
        report.error(path, f"started_at is not ISO-8601: {s['started_at']!r}")

    if doc["status"] == "recording":
        report.warn(path, "session is still marked 'recording' (running now, or the recorder was killed)")
    if doc["discarded_total"] < len(doc["discarded"]):
        report.error(path, "discarded_total is smaller than the discarded list")

    return SessionSummary(
        path=path.parent, type=s["type"], date=date, track=s["track"], layout=s["layout"],
        car=s["car"], status=doc["status"], kept=list(doc["laps"]),
        discarded=list(doc["discarded"]), restarts=doc["restarts"],
    )


def _check_laps(
    session_dir: Path,
    summary: SessionSummary,
    validators,
    report: Report,
    seen_ids: dict[str, Path],
    columns_by_type: dict[str, set[tuple[str, ...]]],
) -> None:
    session_doc = _strict_load(session_dir / "session.json")
    on_disk = sorted(p.name for p in session_dir.glob("lap_*.json"))
    listed = [entry["file"] for entry in session_doc["laps"]]
    for name in sorted(set(listed) - set(on_disk)):
        report.error(session_dir / name, "listed in session.json but missing on disk")
    for name in sorted(set(on_disk) - set(listed)):
        report.error(session_dir / name, "lap file not listed in session.json")
    if len(listed) != len(set(listed)):
        report.error(session_dir / "session.json", "a lap file is listed twice")

    by_file = {entry["file"]: entry for entry in session_doc["laps"]}
    sector_kinds: set[str] = set()

    for name in on_disk:
        path = session_dir / name
        report.lap_files += 1
        try:
            doc = _strict_load(path)
        except (OSError, ValueError) as exc:
            report.error(path, f"cannot read: {exc}")
            continue
        problems = _schema_errors(validators["lap"], doc)
        for problem in problems:
            report.error(path, f"schema: {problem}")
        if problems:
            continue

        lap, columns, rows = doc["lap"], doc["columns"], doc["samples"]
        columns_by_type.setdefault(doc["session"]["type"], set()).add(tuple(columns))

        if doc["session"] != session_doc["session"]:
            report.error(path, "session block differs from session.json")
        if lap["lap_id"] != f"{doc['session']['session_id']}-r{lap['run']}-l{lap['number']}":
            report.error(path, f"lap_id {lap['lap_id']} does not match session/run/lap number")
        if lap["lap_id"] in seen_ids:
            report.error(path, f"duplicate lap_id (also in {seen_ids[lap['lap_id']]})")
        seen_ids[lap["lap_id"]] = path
        entry = by_file.get(name)
        if entry is not None and (
            entry["lap_id"], entry["number"], entry["run"], entry["lap_time_ms"]
        ) != (lap["lap_id"], lap["number"], lap["run"], lap["lap_time_ms"]):
            report.error(path, "does not match its entry in session.json")

        if lap["sample_count"] != len(rows):
            report.error(path, f"sample_count {lap['sample_count']} but {len(rows)} rows")
        bad_rows = [i for i, row in enumerate(rows) if len(row) != len(columns)]
        if bad_rows:
            report.error(path, f"{len(bad_rows)} row(s) with the wrong length (first: row {bad_rows[0]})")
        else:
            elapsed = [row[0] for row in rows]
            if any(b < a for a, b in zip(elapsed, elapsed[1:])):
                report.error(path, "elapsed_ms goes backwards")
            repeats = sum(1 for a, b in zip(elapsed, elapsed[1:]) if b == a)
            if repeats > 0.1 * len(rows):
                report.warn(path, f"{repeats} of {len(rows)} samples repeat the previous lap time "
                                  "(the game's timer updates slower than the sampling rate)")
            gap = lap["lap_time_ms"] - elapsed[-1]
            if abs(gap) > _END_TOLERANCE_MS:
                report.error(path, f"last sample at {elapsed[-1]} ms vs lap time {lap['lap_time_ms']} ms")
            if all(row[1] is None for row in rows):
                report.warn(path, "distance_m is null in every row")
        summary.samples[name] = len(rows)
        sector_kinds.add(_sector_kind(lap["lap_time_ms"], lap["sector_times_ms"]))

    kinds = sector_kinds - {"n/a"}
    summary.sector_note = ", ".join(sorted(kinds)) if kinds else "n/a"
    if "neither sum nor cumulative" in kinds:
        report.warn(session_dir, "sector times neither add up to the lap time nor end on it; "
                                 "their meaning is unverified")


def _sector_kind(lap_time: int, sectors: list[Optional[int]]) -> str:
    if not sectors or any(s is None for s in sectors):
        return "n/a"
    if abs(sum(sectors) - lap_time) <= 5:
        return "per-sector (sum = lap time)"
    if abs(sectors[-1] - lap_time) <= 5:
        return "cumulative (last = lap time)"
    return "neither sum nor cumulative"


# -- output -----------------------------------------------------------------------------------


def format_report(report: Report) -> str:
    lines: list[str] = []
    for s in sorted(report.sessions, key=lambda x: (x.type, x.date, str(x.path))):
        where = s.track + (f"/{s.layout}" if s.layout else "")
        lines.append(
            f"{s.type.upper():<8} {s.date}  {where}  {s.car}  [{s.status}]  "
            f"kept {len(s.kept)}, discarded {len(s.discarded)}"
            + (f", restarts {s.restarts}" if s.restarts else "")
        )
        lines.append(f"  {s.path}")
        best = min((e["lap_time_ms"] for e in s.kept), default=None)
        for e in s.kept:
            mark = "  best" if e["lap_time_ms"] == best else ""
            lines.append(
                f"  lap {e['number']:>3}  {format_lap_time(e['lap_time_ms'])}  {e['file']}  "
                f"{s.samples.get(e['file'], '?')} samples{mark}"
            )
        for e in s.discarded:
            detail = f" ({e['detail']})" if e.get("detail") else ""
            lines.append(
                f"  lap {e['number']:>3}  {format_lap_time(e['lap_time_ms'])}  discarded: {e['reason']}{detail}"
            )
        lines.append(f"  sector times: {s.sector_note}")
        lines.append("")
    for issue in report.issues:
        lines.append(f"{issue.level.upper():<7} {issue.where}: {issue.message}")
    lines.append(
        f"\n{len(report.sessions)} session(s), {report.lap_files} lap file(s), "
        f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)"
    )
    return "\n".join(lines)
