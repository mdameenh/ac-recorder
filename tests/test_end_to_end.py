"""Whole pipeline against the simulated game: backend -> connection -> detector -> sampler ->
Runner -> LapRecorder -> files -> validator. No real sleeping: one fake clock drives everything."""

from datetime import timezone

import pytest

from recorder.ac_shared_memory import AcConnection
from recorder.channels import build_channels
from recorder.config import Config
from recorder.recording import LapRecorder
from recorder.runner import Runner
from recorder.session_detector import SessionDetector
from recorder.simulator import SimulatedBackend
from recorder.telemetry_sampler import TelemetrySampler
from recorder.validate import format_report, validate_tree

from data_helpers import lap_files, load, session_dirs
from test_sampler_and_runner import SimClock


def run_sim(tmp_path, scenario, seconds, *, config=None, **sim):
    config = config or Config()
    clock = SimClock()
    backend = SimulatedBackend(scenario, clock=clock, **sim)
    connection = AcConnection(backend, clock=clock)
    sampler = TelemetrySampler(build_channels(config.channel_groups))
    results = []
    recorder = LapRecorder(config, tmp_path, sampler.channel_names, date_tz=timezone.utc,
                           on_result=lambda r, p, s: results.append(r))
    runner = Runner(connection, SessionDetector(config), config, sampler=sampler,
                    on_event=recorder.on_event, on_sample=recorder.on_sample,
                    clock=clock, sleep=clock.sleep)
    runner.run(max_seconds=seconds)
    recorder.close()
    return recorder, results


def outcome(results):
    return [(r.run, r.number, r.reason or "kept") for r in results]


def test_practice_session_end_to_end(tmp_path):
    rec, results = run_sim(tmp_path, "practice", 62, lap_time_s=12.0, cut_laps={2})
    # lap 1: out-lap from the pit lane; lap 3: ran wide; laps 2, 4 and 5 are clean
    assert outcome(results)[:5] == [
        (1, 1, "pit_lane"), (1, 2, "kept"), (1, 3, "track_limits"), (1, 4, "kept"), (1, 5, "kept"),
    ]
    (session_dir,) = session_dirs(tmp_path)
    assert "/practice/" in session_dir.as_posix()
    assert len(lap_files(session_dir)) == rec.kept == 3
    lap = load(lap_files(session_dir)[0])
    assert lap["lap"]["lap_time_ms"] == 12_000
    assert lap["lap"]["sector_times_ms"] == [3500, 4000, 4500]
    assert lap["session"]["track"] == "sim_ring" and lap["session"]["layout"] == "grand_prix"
    # ~20 Hz: a 12 s lap has about 240 samples
    assert 235 <= lap["lap"]["sample_count"] <= 241
    elapsed = [row[0] for row in lap["samples"]]
    assert elapsed[0] <= 100 and elapsed == sorted(set(elapsed)) and 11_800 <= elapsed[-1] < 12_000
    report = validate_tree(tmp_path)
    assert report.errors == [] and report.warnings == []
    text = format_report(report)
    assert "kept 3" in text and "0:12.000" in text and "track_limits" in text


def test_race_session_is_stored_under_race_with_the_same_columns(tmp_path):
    run_sim(tmp_path, "practice", 40, lap_time_s=12.0)
    run_sim(tmp_path, "race", 40, lap_time_s=12.0)
    kinds = sorted(p.parts[-4] for p in session_dirs(tmp_path))
    assert kinds == ["practice", "race"]
    columns = {tuple(load(lap_files(d)[0])["columns"]) for d in session_dirs(tmp_path)}
    assert len(columns) == 1
    report = validate_tree(tmp_path)
    assert report.errors == [] and report.warnings == []
    assert {s.type for s in report.sessions} == {"practice", "race"}


def test_qualifying_is_never_recorded(tmp_path):
    rec, results = run_sim(tmp_path, "qualify", 40, lap_time_s=12.0)
    assert results == [] and rec.kept == 0
    assert list(tmp_path.iterdir()) == []


def test_a_late_recorder_start_still_records_the_first_lap(tmp_path):
    # the recorder connects 1.9 s after the lap began (standing start): that lap is a full lap
    rec, results = run_sim(tmp_path, "practice", 40, lap_time_s=12.0, start_offset_s=1.9, pit_exit_s=0.0)
    assert [(r.number, r.kept) for r in results[:3]] == [(1, True), (2, True), (3, True)]
    assert all(load(p)["lap"]["lap_time_ms"] == 12_000 for d in session_dirs(tmp_path) for p in lap_files(d))
    first = load(lap_files(session_dirs(tmp_path)[0])[0])
    assert 1_900 <= first["lap"]["quality"]["start_offset_ms"] <= 2_000
    assert validate_tree(tmp_path).errors == []


def test_recording_that_starts_mid_lap_does_not_produce_a_partial_lap(tmp_path):
    rec, results = run_sim(tmp_path, "practice", 40, lap_time_s=12.0, start_offset_s=6.0, pit_exit_s=0.0)
    assert (results[0].number, results[0].reason) == (1, "partial_lap")
    assert [r.number for r in results if r.kept] == [2, 3]


def test_restart_creates_a_new_run_in_the_same_session(tmp_path):
    rec, results = run_sim(tmp_path, "restart", 60, lap_time_s=10.0, restart_after_s=25.0)
    runs = {r.run for r in results}
    assert runs == {1, 2}
    (session_dir,) = session_dirs(tmp_path)
    session = load(session_dir / "session.json")
    assert session["restarts"] == 1
    assert any(d["reason"] == "session_restart" for d in session["discarded"])
    assert validate_tree(tmp_path).errors == []


def test_game_exit_closes_the_session_and_keeps_finished_laps(tmp_path):
    rec, results = run_sim(tmp_path, "exit", 60, lap_time_s=10.0, exit_after_s=35.0)
    (session_dir,) = session_dirs(tmp_path)
    session = load(session_dir / "session.json")
    assert session["status"] == "complete" and session["end_reason"] == "game_disconnected"
    assert len(session["laps"]) >= 2
    assert validate_tree(tmp_path).errors == []


def test_lower_sample_rate_still_records_laps(tmp_path):
    rec, results = run_sim(tmp_path, "practice", 40, lap_time_s=12.0,
                           config=Config(sample_rate_hz=5.0))
    assert rec.kept >= 2
    lap = load(lap_files(session_dirs(tmp_path)[0])[0])
    assert 58 <= lap["lap"]["sample_count"] <= 61
