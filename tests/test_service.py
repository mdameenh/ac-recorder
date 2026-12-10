"""The tray's recording service, against the simulated game (real time, short laps)."""

import json
import time

import pytest

from recorder.config import Config
from recorder.service import (
    IDLE, PAUSED, PROBLEM, RECORDING, WAITING, RecorderService, describe, pretty,
)
from recorder.session_detector import SessionInfo
from recorder.simulator import SimulatedBackend


def info(category="practice", track="spa", layout=None):
    return SessionInfo(session_id="s", category=category, raw_type=0, raw_type_name="PRACTICE",
                       track=track, layout=layout, car="c", started_at="2026-12-05T10:00:00+00:00",
                       sm_version="", ac_version="", track_length_m=7000.0)


def facts(**over):
    base = dict(running=True, pages_present=True, info=info(), recording_allowed=True,
                kept=0, discarded=0, write_errors=0, last_lap="", error=None)
    base.update(over)
    return describe(**base)


# -- the status line (pure) ----------------------------------------------------------------------


def test_status_for_each_situation():
    assert facts().state == RECORDING and facts().text == "Recording Practice · Spa"
    assert facts(info=info("race", "ks_nordschleife", "touristenfahrten")).text == \
        "Recording Race · Ks Nordschleife · Touristenfahrten"
    assert facts(pages_present=False).state == WAITING
    assert facts(info=None, recording_allowed=False).state == IDLE
    assert "no Practice or Race" in facts(info=info(category=None), recording_allowed=False).text
    assert "paused" in facts(recording_allowed=False).text  # in game, session paused
    assert facts(running=False).state == PAUSED and facts(running=False).text == "Recording paused"


def test_problems_win_over_everything_else():
    assert facts(write_errors=2).state == PROBLEM and "2 lap(s)" in facts(write_errors=2).text
    assert facts(error="OSError: disk", running=False).state == PROBLEM
    assert facts(error="OSError: disk").text == "Stopped by an error: OSError: disk"


def test_detail_line_counts_laps_and_names_the_last_one():
    s = facts(kept=3, discarded=1, last_lap="lap 4 2:03.942 saved")
    assert s.detail == "3 saved, 1 discarded · last: lap 4 2:03.942 saved"
    assert facts().detail == "0 saved, 0 discarded"


def test_pretty_names():
    assert pretty("rss_formula_hybrid_2026") == "Rss Formula Hybrid 2026"
    assert pretty(None) == ""


# -- the service itself --------------------------------------------------------------------------


def wait_for(predicate, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def make_service(tmp_path, **sim):
    sim.setdefault("lap_time_s", 1.0)
    sim.setdefault("pit_exit_s", 0.0)
    config = Config(min_lap_time_ms=500)
    return RecorderService(config, tmp_path, backend_factory=lambda: SimulatedBackend("practice", **sim))


def test_records_laps_and_reports_status(tmp_path):
    service = make_service(tmp_path)
    assert service.status().state == PAUSED  # nothing started yet
    service.start()
    try:
        assert wait_for(lambda: service.status().state == RECORDING)
        assert wait_for(lambda: service.kept >= 2), service.status()
        status = service.status()
        assert status.kept >= 2 and "saved" in status.detail
        assert status.text.startswith("Recording Practice")
    finally:
        service.stop()
    assert not service.running
    sessions = list(tmp_path.rglob("session.json"))
    assert len(sessions) == 1
    assert json.loads(sessions[0].read_text())["status"] == "complete"  # closed cleanly
    assert len(list(tmp_path.rglob("lap_*.json"))) == service.kept


def test_pause_and_resume_start_a_new_session_without_losing_laps(tmp_path):
    service = make_service(tmp_path)
    service.start()
    assert wait_for(lambda: service.kept >= 1)
    service.toggle()  # pause
    assert not service.running and service.status().state == PAUSED
    kept = service.kept
    service.toggle()  # resume
    try:
        assert service.running
        assert wait_for(lambda: service.kept >= kept + 1)
    finally:
        service.stop()
    assert len(list(tmp_path.rglob("session.json"))) == 2
    assert len(list(tmp_path.rglob("lap_*.json"))) == service.kept


def test_start_twice_runs_one_loop(tmp_path):
    service = make_service(tmp_path)
    service.start()
    thread = service._thread
    service.start()
    assert service._thread is thread
    service.stop()


class NoGame:
    """A backend whose shared memory never exists (the game is not running)."""

    def open(self):
        return False

    def close(self):
        pass

    def read(self, page):
        return None


def test_no_game_means_waiting(tmp_path):
    service = RecorderService(Config(), tmp_path, backend_factory=NoGame)
    service.start()
    try:
        assert wait_for(lambda: service.status().state == WAITING, 5.0), service.status()
        assert service.status().text == "Waiting for Assetto Corsa"
    finally:
        service.stop()
    assert list(tmp_path.iterdir()) == []  # nothing recorded, no empty folders


def test_a_crash_in_the_loop_is_reported_not_raised(tmp_path):
    def broken():
        raise RuntimeError("shared memory exploded")

    service = RecorderService(Config(), tmp_path, backend_factory=broken)
    service.start()
    assert wait_for(lambda: service.status().state == PROBLEM, 5.0)
    assert "shared memory exploded" in service.status().text
    service.stop()
    service.start()  # resume tries again (and reports again)
    assert wait_for(lambda: service.status().state == PROBLEM, 5.0)
    service.stop()


def test_an_unwritable_data_dir_is_a_problem_not_a_crash(tmp_path):
    blocker = tmp_path / "data"
    blocker.write_text("a file where a folder should be")
    service = make_service(blocker)
    service.start()
    try:
        assert wait_for(lambda: service.status().state == PROBLEM, 15.0), service.status()
    finally:
        service.stop()
