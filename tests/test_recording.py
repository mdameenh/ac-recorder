import logging

import pytest

from recorder.config import Config
from recorder.json_writer import SessionStore
from recorder.recording import LapRecorder, column_units
from recorder.session_detector import EventKind, SessionEvent
from recorder.telemetry_sampler import Sample
from recorder.validate import format_report, validate_tree

from data_helpers import (
    CHANNELS,
    LAP,
    TICKS_PER_LAP,
    lap_files,
    load,
    make_info,
    record_stream,
    session_dirs,
)
from stream import Stream, drive


def test_three_laps_are_written_and_the_session_is_closed(tmp_path):
    results = []
    rec = record_stream(tmp_path, make_info(), 3 * TICKS_PER_LAP + 10, results=results)
    (session_dir,) = session_dirs(tmp_path)
    assert [p.name for p in lap_files(session_dir)] == ["lap_001.json", "lap_002.json", "lap_003.json"]
    session = load(session_dir / "session.json")
    assert session["status"] == "complete" and session["end_reason"] == "session_ended"
    assert [e["number"] for e in session["laps"]] == [1, 2, 3]
    assert rec.kept == 3 and rec.write_errors == 0
    # the partial lap 4 in progress at the end is accounted for, not silently lost
    assert session["discarded"][-1]["reason"] == "session_ended"
    assert all(path is not None for r, path in results if r.kept)
    assert validate_tree(tmp_path).errors == []


def test_every_lap_is_saved_exactly_once(tmp_path):
    record_stream(tmp_path, make_info(), 5 * TICKS_PER_LAP + 10)
    (session_dir,) = session_dirs(tmp_path)
    ids = [load(p)["lap"]["lap_id"] for p in lap_files(session_dir)]
    assert len(ids) == len(set(ids)) == 5


def test_discarded_laps_are_listed_with_reasons_but_not_written(tmp_path):
    stream = Stream(LAP)
    rec = LapRecorder(Config(), tmp_path, CHANNELS)
    info = make_info()
    rec.on_event(SessionEvent(EventKind.SESSION_STARTED, info))
    pit = lambda i: {"in_pit_lane": True} if i < 100 else {}
    for values in drive(stream, 2 * TICKS_PER_LAP + 10, pit):
        rec.on_sample(Sample(values, 0, 0), info)
    rec.on_event(SessionEvent(EventKind.SESSION_ENDED, info, reason="status_off"))
    (session_dir,) = session_dirs(tmp_path)
    session = load(session_dir / "session.json")
    assert [e["number"] for e in session["laps"]] == [2]
    assert (1, "pit_lane") in [(e["number"], e["reason"]) for e in session["discarded"]]
    assert len(lap_files(session_dir)) == 1


def test_restart_aborts_the_lap_and_later_laps_do_not_overwrite(tmp_path):
    rec = LapRecorder(Config(), tmp_path, CHANNELS)
    info = make_info()
    rec.on_event(SessionEvent(EventKind.SESSION_STARTED, info))
    for values in drive(Stream(LAP), 2 * TICKS_PER_LAP + 10):  # laps 1, 2 saved
        rec.on_sample(Sample(values, 0, 0), info)
    for values in drive(Stream(LAP), 500):  # part of lap 3, then the player restarts
        rec.on_sample(Sample(values, 0, 0), info)
    rec.on_event(SessionEvent(EventKind.SESSION_RESTARTED, info))
    for values in drive(Stream(LAP), TICKS_PER_LAP + 10):  # a fresh run: its lap 1 is kept
        rec.on_sample(Sample(values, 0, 0), info)
    rec.on_event(SessionEvent(EventKind.SESSION_ENDED, info, reason="status_off"))

    (session_dir,) = session_dirs(tmp_path)
    session = load(session_dir / "session.json")
    assert session["restarts"] == 1
    assert len(lap_files(session_dir)) == 3  # lap_001, lap_002, lap_003: nothing overwritten
    assert [(e["run"], e["number"]) for e in session["laps"]] == [(1, 1), (1, 2), (2, 1)]
    assert len({e["lap_id"] for e in session["laps"]}) == 3
    assert any(d["reason"] == "session_restart" and d["run"] == 1 for d in session["discarded"])
    assert validate_tree(tmp_path).errors == []


def test_game_disconnect_is_recorded_as_the_end_reason(tmp_path):
    rec = LapRecorder(Config(), tmp_path, CHANNELS)
    info = make_info()
    rec.on_event(SessionEvent(EventKind.SESSION_STARTED, info))
    for values in drive(Stream(LAP), 700):
        rec.on_sample(Sample(values, 0, 0), info)
    rec.on_event(SessionEvent(EventKind.SESSION_ENDED, info, reason="game_disconnected"))
    session = load(session_dirs(tmp_path)[0] / "session.json")
    assert session["status"] == "complete" and session["end_reason"] == "game_disconnected"
    assert session["discarded"][0]["reason"] == "game_disconnected"
    assert session["laps"] == []


def test_close_finishes_the_session_when_the_recorder_stops(tmp_path):
    rec = record_stream(tmp_path, make_info(), TICKS_PER_LAP + 10, close=False)
    rec.close()
    session = load(session_dirs(tmp_path)[0] / "session.json")
    assert session["status"] == "complete" and session["end_reason"] == "recorder_stopped"
    rec.close()  # idempotent


def test_an_unfinished_session_stays_marked_recording_if_the_recorder_is_killed(tmp_path):
    record_stream(tmp_path, make_info(), TICKS_PER_LAP + 10, close=False)
    session = load(session_dirs(tmp_path)[0] / "session.json")
    assert session["status"] == "recording" and len(session["laps"]) == 1  # lap 1 already safe
    report = validate_tree(tmp_path)
    assert report.errors == [] and any("recording" in w.message for w in report.warnings)


def test_a_failing_write_never_raises_into_the_loop_and_recording_continues(tmp_path, monkeypatch, caplog):
    results = []
    rec = LapRecorder(Config(), tmp_path, CHANNELS,
                      on_result=lambda r, p, s: results.append((r.number, r.kept, p)))
    info = make_info()
    rec.on_event(SessionEvent(EventKind.SESSION_STARTED, info))

    real = SessionStore.save_lap
    calls = {"n": 0}

    def flaky(self, result):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk full")
        return real(self, result)

    monkeypatch.setattr(SessionStore, "save_lap", flaky)
    with caplog.at_level(logging.ERROR):
        for values in drive(Stream(LAP), 3 * TICKS_PER_LAP + 10):
            rec.on_sample(Sample(values, 0, 0), info)
    assert rec.write_errors == 1 and rec.kept == 2
    assert results[0] == (1, True, None)  # reported as kept but not saved
    assert results[1][2] is not None
    assert "failed to save lap 1" in caplog.text


def test_unusable_data_dir_is_reported_without_crashing(tmp_path, caplog):
    blocker = tmp_path / "data"
    blocker.write_text("i am a file, not a folder")
    rec = LapRecorder(Config(), blocker, CHANNELS)
    info = make_info()
    with caplog.at_level(logging.ERROR):
        rec.on_event(SessionEvent(EventKind.SESSION_STARTED, info))
        for values in drive(Stream(LAP), TICKS_PER_LAP + 10):
            rec.on_sample(Sample(values, 0, 0), info)
        rec.on_event(SessionEvent(EventKind.SESSION_ENDED, info, reason="status_off"))
    assert rec.kept == 0 and rec.write_errors >= 2
    assert "cannot create the session folder" in caplog.text


def test_ignored_sessions_and_samples_without_a_session_do_nothing(tmp_path):
    rec = LapRecorder(Config(), tmp_path, CHANNELS)
    rec.on_sample(Sample({"lap_count": 0}, 0, 0), make_info())  # no session started
    rec.on_event(SessionEvent(EventKind.SESSION_IGNORED, make_info()))
    rec.on_event(SessionEvent(EventKind.GAME_CONNECTED))
    assert list(tmp_path.iterdir()) == []


def test_missing_channel_groups_are_rejected_up_front(tmp_path):
    with pytest.raises(ValueError, match="lap channels|missing"):
        LapRecorder(Config(), tmp_path, ["speed_kmh", "rpm"])


def test_a_new_session_while_one_is_open_closes_the_old_one(tmp_path):
    rec = LapRecorder(Config(), tmp_path, CHANNELS)
    first, second = make_info(session_id="s1"), make_info(session_id="s2", track="monza")
    rec.on_event(SessionEvent(EventKind.SESSION_STARTED, first))
    rec.on_event(SessionEvent(EventKind.SESSION_STARTED, second))
    # s1 had nothing in it, so it leaves no folder; s2 is the one still recording
    statuses = {load(d / "session.json")["session"]["session_id"]: load(d / "session.json")["status"]
                for d in session_dirs(tmp_path)}
    assert statuses == {"s2": "recording"}


def test_a_session_where_nothing_happened_leaves_no_folders(tmp_path):
    rec = LapRecorder(Config(), tmp_path, CHANNELS)
    info = make_info()
    rec.on_event(SessionEvent(EventKind.SESSION_STARTED, info))
    assert len(session_dirs(tmp_path)) == 1  # visible while it runs
    rec.on_event(SessionEvent(EventKind.SESSION_ENDED, info, reason="status_off"))
    assert list(tmp_path.iterdir()) == []


def test_discard_details_reach_session_json_and_the_validate_table(tmp_path):
    rec = LapRecorder(Config(), tmp_path, CHANNELS)
    info = make_info()
    rec.on_event(SessionEvent(EventKind.SESSION_STARTED, info))
    pit = lambda i: {"in_pit_lane": True} if i < 100 else {}
    for values in drive(Stream(LAP), 2 * TICKS_PER_LAP + 10, pit):
        rec.on_sample(Sample(values, 0, 0), info)
    rec.on_event(SessionEvent(EventKind.SESSION_ENDED, info, reason="status_off"))
    session = load(session_dirs(tmp_path)[0] / "session.json")
    assert "pit box or pit lane" in session["discarded"][0]["detail"]
    report = validate_tree(tmp_path)
    assert report.errors == []
    assert "discarded: pit_lane (in the pit box or pit lane" in format_report(report)


def test_units_cover_the_lap_file_columns():
    units = column_units(["elapsed_ms", "distance_m", "speed_kmh", "tyre_pressure_fl_psi", "nope"])
    assert units == {"elapsed_ms": "ms", "distance_m": "m", "speed_kmh": "km/h",
                     "tyre_pressure_fl_psi": "psi"}
