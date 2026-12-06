from datetime import datetime, timezone

import pytest

from recorder.config import Config
from recorder.session_detector import (
    EventKind,
    SessionDetector,
    classify_session,
    session_type_name,
)
from recorder.shm_layout import AcSessionType, AcStatus

from helpers import make_pages


def make_detector(**cfg):
    counter = iter(range(1, 1000))
    return SessionDetector(
        Config(**cfg),
        wall_clock=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc),
        id_factory=lambda now: f"sess-{next(counter)}",
    )


def kinds(events):
    return [e.kind for e in events]


@pytest.mark.parametrize(
    "raw, expected",
    [
        (AcSessionType.PRACTICE, "practice"),
        (AcSessionType.RACE, "race"),
        (AcSessionType.QUALIFY, None),
        (AcSessionType.HOTLAP, None),
        (AcSessionType.TIME_ATTACK, None),
        (AcSessionType.DRIFT, None),
        (AcSessionType.DRAG, None),
        (AcSessionType.UNKNOWN, None),
        (42, None),
    ],
)
def test_classification(raw, expected):
    assert classify_session(raw) == expected


def test_session_type_name_handles_unknown_values():
    assert session_type_name(2) == "RACE"
    assert session_type_name(42) == "UNKNOWN(42)"


def test_connect_then_start_practice():
    det = make_detector()
    events = det.update(make_pages(session=AcSessionType.PRACTICE))
    assert kinds(events) == [EventKind.GAME_CONNECTED, EventKind.SESSION_STARTED]
    info = det.info
    assert info.category == "practice" and info.recordable
    assert info.raw_type == 0 and info.raw_type_name == "PRACTICE"
    assert (info.track, info.layout, info.car) == ("monza", "gp", "ks_car")
    assert info.started_at == "2026-11-28T12:00:00+00:00"
    assert det.recording_allowed


def test_race_is_classified_as_race():
    det = make_detector()
    det.update(make_pages(session=AcSessionType.RACE))
    assert det.info.category == "race"


@pytest.mark.parametrize("raw", [AcSessionType.QUALIFY, AcSessionType.HOTLAP, AcSessionType.DRIFT])
def test_other_modes_are_never_recorded(raw):
    det = make_detector()
    events = det.update(make_pages(session=raw))
    assert EventKind.SESSION_STARTED not in kinds(events)
    assert EventKind.SESSION_IGNORED in kinds(events)
    assert det.info.category is None
    assert not det.recording_allowed


def test_no_session_while_status_off():
    det = make_detector()
    events = det.update(make_pages(status=AcStatus.OFF))
    assert kinds(events) == [EventKind.GAME_CONNECTED]
    assert det.info is None and not det.recording_allowed


def test_waits_until_metadata_is_filled_in():
    det = make_detector()
    det.update(make_pages(track=""))  # game still loading: empty track
    assert det.info is None
    events = det.update(make_pages())
    assert kinds(events) == [EventKind.SESSION_STARTED]


def test_pause_keeps_session_but_blocks_recording():
    det = make_detector()
    det.update(make_pages())
    events = det.update(make_pages(status=AcStatus.PAUSE))
    assert events == []
    assert det.info is not None and not det.recording_allowed
    det.update(make_pages(status=AcStatus.LIVE))
    assert det.recording_allowed


def test_replay_blocks_recording():
    det = make_detector()
    det.update(make_pages())
    det.update(make_pages(status=AcStatus.REPLAY))
    assert not det.recording_allowed


def test_return_to_menu_ends_session_and_next_session_gets_new_id():
    det = make_detector()
    det.update(make_pages())
    first = det.info.session_id
    events = det.update(make_pages(status=AcStatus.OFF))
    assert kinds(events) == [EventKind.SESSION_ENDED]
    assert events[0].reason == "status_off"
    events = det.update(make_pages(status=AcStatus.LIVE))
    assert kinds(events) == [EventKind.SESSION_STARTED]
    assert det.info.session_id != first


def test_change_of_type_track_or_car_starts_a_new_session():
    det = make_detector()
    det.update(make_pages())
    for change in (
        dict(session=AcSessionType.RACE),
        dict(session=AcSessionType.RACE, track="spa"),
        dict(session=AcSessionType.RACE, track="spa", car="other_car"),
        dict(session=AcSessionType.RACE, track="spa", car="other_car", layout="short"),
    ):
        before = det.info.session_id
        events = det.update(make_pages(**change))
        assert kinds(events) == [EventKind.SESSION_ENDED, EventKind.SESSION_STARTED]
        assert events[0].reason == "session_changed"
        assert det.info.session_id != before


def test_unchanged_snapshots_produce_no_events():
    det = make_detector()
    det.update(make_pages())
    for _ in range(5):
        assert det.update(make_pages()) == []


def test_disconnect_ends_session_and_reconnect_starts_a_new_one():
    det = make_detector()
    det.update(make_pages())
    first = det.info.session_id
    events = det.update(None)
    assert kinds(events) == [EventKind.SESSION_ENDED, EventKind.GAME_DISCONNECTED]
    assert events[0].reason == "game_disconnected"
    assert det.info is None and not det.connected
    assert det.update(None) == []  # already disconnected: silent
    events = det.update(make_pages())
    assert kinds(events) == [EventKind.GAME_CONNECTED, EventKind.SESSION_STARTED]
    assert det.info.session_id != first


def test_lap_counter_drop_is_a_restart_and_keeps_session_id():
    det = make_detector()
    det.update(make_pages(laps=0))
    sid = det.info.session_id
    det.update(make_pages(laps=1))
    det.update(make_pages(laps=2))
    events = det.update(make_pages(laps=0))
    assert kinds(events) == [EventKind.SESSION_RESTARTED]
    assert det.restart_count == 1
    assert det.info.session_id == sid


def test_normal_lap_progress_is_not_a_restart():
    det = make_detector()
    for laps in (0, 0, 1, 1, 2, 3):
        assert EventKind.SESSION_RESTARTED not in kinds(det.update(make_pages(laps=laps)))


def test_distance_based_restart_is_opt_in():
    off = make_detector()
    off.update(make_pages(distance=5000.0))
    assert off.update(make_pages(distance=10.0)) == []

    on = make_detector(restart_distance_drop_m=100.0)
    on.update(make_pages(distance=5000.0))
    events = on.update(make_pages(distance=10.0))
    assert kinds(events) == [EventKind.SESSION_RESTARTED]


def test_restart_is_not_checked_for_unrecorded_modes():
    det = make_detector()
    det.update(make_pages(session=AcSessionType.HOTLAP, laps=3))
    assert det.update(make_pages(session=AcSessionType.HOTLAP, laps=0)) == []


def test_player_name_never_appears_in_session_info():
    from recorder.shm_layout import set_wstr

    pages = make_pages()
    set_wstr(pages.static.playerName, "Secret")
    det = make_detector()
    det.update(pages)
    assert "Secret" not in repr(det.info)
