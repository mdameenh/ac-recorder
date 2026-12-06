import errno
import json
import os
from datetime import timedelta, timezone
from pathlib import Path

import pytest

from recorder import json_writer as jw
from recorder.json_writer import (
    SessionStore,
    build_lap_document,
    dumps_lap,
    replace_file,
    sanitize_component,
    sweep_stale_temp_files,
    track_layout_dirname,
    write_new_file,
)
from recorder.lap_detector import LapResult
from recorder.validate import _validators

from data_helpers import kept_results, lap_files, load, make_info


def leftovers(directory: Path):
    return [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]


# -- names -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ks_nordschleife", "ks_nordschleife"),
        ("spa", "spa"),
        ("a b/c:d*e?", "a_b_c_d_e"),
        ("..hidden..", "hidden"),
        ("", "unknown"),
        (None, "unknown"),
        ("///", "unknown"),
        ("CON", "_CON"),
        ("com1.txt", "_com1.txt"),
        ("Nürburgring", "N_rburgring"),
    ],
)
def test_sanitize_component(raw, expected):
    assert sanitize_component(raw) == expected


def test_sanitize_limits_length_and_never_ends_with_a_dot():
    out = sanitize_component("x" * 200)
    assert len(out) <= 60 and not out.endswith(".")
    assert not sanitize_component("a" * 59 + ".b").endswith(".")


def test_track_layout_dirname():
    assert track_layout_dirname("spa", None) == "spa"
    assert track_layout_dirname("monza", "gp layout") == "monza__gp_layout"


# -- atomic writes ---------------------------------------------------------------------------


def test_write_new_file_creates_and_leaves_no_temp(tmp_path):
    target = tmp_path / "lap_001.json"
    write_new_file(target, b"hello")
    assert target.read_bytes() == b"hello"
    assert leftovers(tmp_path) == []


def test_write_new_file_never_overwrites(tmp_path):
    target = tmp_path / "lap_001.json"
    target.write_bytes(b"original")
    with pytest.raises(FileExistsError):
        write_new_file(target, b"new")
    assert target.read_bytes() == b"original"
    assert leftovers(tmp_path) == []


def test_write_new_file_fallback_without_hard_links(tmp_path, monkeypatch):
    def no_links(src, dst):
        raise OSError(errno.EPERM, "hard links not supported")

    monkeypatch.setattr(jw.os, "link", no_links)
    target = tmp_path / "a.json"
    write_new_file(target, b"data")
    assert target.read_bytes() == b"data" and leftovers(tmp_path) == []
    with pytest.raises(FileExistsError):  # the fallback must not overwrite either
        write_new_file(target, b"other")
    assert target.read_bytes() == b"data" and leftovers(tmp_path) == []


def test_crash_while_writing_leaves_no_file_under_the_final_name(tmp_path, monkeypatch):
    def boom(fd):
        raise OSError(errno.EIO, "disk error")

    monkeypatch.setattr(jw.os, "fsync", boom)
    target = tmp_path / "lap_001.json"
    with pytest.raises(OSError):
        write_new_file(target, b"x" * 1000)
    assert not target.exists() and leftovers(tmp_path) == []


def test_replace_file_is_atomic_replace(tmp_path):
    target = tmp_path / "session.json"
    target.write_bytes(b"old")
    replace_file(target, b"new")
    assert target.read_bytes() == b"new" and leftovers(tmp_path) == []


def test_failed_replace_keeps_the_old_content(tmp_path, monkeypatch):
    target = tmp_path / "session.json"
    target.write_bytes(b"old")

    def boom(src, dst):
        raise OSError(errno.EACCES, "locked")

    monkeypatch.setattr(jw.os, "replace", boom)
    with pytest.raises(OSError):
        replace_file(target, b"new")
    assert target.read_bytes() == b"old" and leftovers(tmp_path) == []


def test_sweep_removes_only_stale_temp_files(tmp_path):
    (tmp_path / "a").mkdir()
    stale = tmp_path / "a" / ".lap_003.json.x1y2.tmp"
    keep = tmp_path / "a" / "lap_001.json"
    stale.write_text("partial")
    keep.write_text("{}")
    assert sweep_stale_temp_files(tmp_path) == 1
    assert not stale.exists() and keep.exists()
    assert sweep_stale_temp_files(tmp_path / "missing") == 0


# -- documents -------------------------------------------------------------------------------


def test_lap_document_structure_and_columns():
    info, result = make_info(), kept_results(1)[0]
    doc = build_lap_document(info, result, completed_at="2026-11-28T12:30:00+00:00")
    assert doc["schema_version"] == 1
    assert doc["columns"][:2] == ["elapsed_ms", "distance_m"]
    assert not {"lap_count", "lap_time_ms", "track_distance_m", "in_pit", "in_pit_lane",
                "last_lap_time_ms", "best_lap_time_ms", "elapsed_ms_session"} & set(doc["columns"][2:])
    assert all(len(row) == len(doc["columns"]) for row in doc["samples"])
    assert doc["samples"][0][0] == result.samples[0]["lap_time_ms"]  # game lap timer
    assert doc["lap"]["lap_id"] == f"{info.session_id}-r1-l{result.number}"
    assert doc["lap"]["lap_time_ms"] == result.lap_time_ms
    assert doc["lap"]["sample_count"] == len(doc["samples"])
    assert doc["lap"]["validity"]["game_flag"] is None
    assert doc["session"]["type"] == "practice"
    assert set(doc["lap"]["quality"]) == {"start_offset_ms", "max_sample_gap_ms"}


def test_only_kept_laps_can_be_written():
    info = make_info()
    dropped = LapResult(1, 1, False, "pit_lane", "", None, [])
    with pytest.raises(ValueError):
        build_lap_document(info, dropped)


def test_lap_file_is_strict_json_one_row_per_line():
    doc = build_lap_document(make_info(), kept_results(1)[0])
    data = dumps_lap(doc)
    parsed = json.loads(data)
    assert parsed["samples"] == doc["samples"]
    assert data.count(b"\n") == len(doc["samples"]) + 2  # opening line + rows + closing


def test_nan_cannot_reach_a_file():
    doc = build_lap_document(make_info(), kept_results(1)[0])
    doc["samples"][3][2] = float("nan")
    with pytest.raises(ValueError):
        dumps_lap(doc)


def test_documents_and_schema_agree():
    validators = _validators()
    doc = build_lap_document(make_info(), kept_results(1)[0])
    assert list(validators["lap"].iter_errors(json.loads(dumps_lap(doc)))) == []
    broken = json.loads(dumps_lap(doc))
    del broken["lap"]["lap_time_ms"]
    assert list(validators["lap"].iter_errors(broken))
    wrong_version = json.loads(dumps_lap(doc))
    wrong_version["schema_version"] = 2
    assert list(validators["lap"].iter_errors(wrong_version))


# -- SessionStore ----------------------------------------------------------------------------


def make_store(tmp_path, info=None, **kw):
    meta = {"version": "t", "sample_rate_hz": 20.0, "channel_groups": ["core"], "lap_policy": {}}
    return SessionStore(tmp_path, info or make_info(), recorder_meta=meta,
                        date_tz=timezone.utc, **kw)


def test_directory_layout(tmp_path):
    store = make_store(tmp_path, make_info(layout="gp layout", track="monza"))
    assert store.dir == (tmp_path / "practice" / "2026-11-28" / "monza__gp_layout"
                         / "session_20261128T120000Z-abc123")
    store.begin()
    assert store.session_path.exists()


def test_date_folder_uses_the_requested_timezone(tmp_path):
    info = make_info(started_at="2026-11-28T23:30:00+00:00")
    assert make_store(tmp_path, info).dir.parts[-3] == "2026-11-28"
    amsterdam = SessionStore(tmp_path, info, recorder_meta={}, date_tz=timezone(timedelta(hours=1)))
    assert amsterdam.dir.parts[-3] == "2026-11-29"


def test_race_goes_under_race(tmp_path):
    assert make_store(tmp_path, make_info("race")).dir.parts[-4] == "race"


def test_unrecordable_sessions_are_refused(tmp_path):
    info = make_info()
    info = type(info)(**{**info.__dict__, "category": None})
    with pytest.raises(ValueError):
        make_store(tmp_path, info)


def test_session_lifecycle_and_numbering(tmp_path):
    store = make_store(tmp_path)
    store.begin()
    assert load(store.session_path)["status"] == "recording"
    laps = kept_results(2)
    first = store.save_lap(laps[0])
    second = store.save_lap(laps[1])
    assert [first.name, second.name] == ["lap_001.json", "lap_002.json"]
    store.note_discard(LapResult(3, 3, False, "pit_lane", "in the pit box", None, []))
    store.note_restart()
    store.end("status_off")

    session = load(store.session_path)
    assert session["status"] == "complete" and session["end_reason"] == "status_off"
    assert session["restarts"] == 1 and session["discarded_total"] == 1
    assert [e["file"] for e in session["laps"]] == ["lap_001.json", "lap_002.json"]
    assert session["discarded"][0]["reason"] == "pit_lane"
    assert session["discarded"][0]["detail"] == "in the pit box"
    validators = _validators()
    assert list(validators["session"].iter_errors(session)) == []
    for path in lap_files(store.dir):
        assert list(validators["lap"].iter_errors(load(path))) == []
    assert leftovers(store.dir) == []


def test_an_empty_session_is_removed_with_its_empty_parents_but_not_its_neighbours(tmp_path):
    keeper = make_store(tmp_path, make_info(session_id="keeper"))
    keeper.begin()
    keeper.note_discard(LapResult(1, 1, False, "pit_lane", "", None, []))
    keeper.end("status_off")
    empty = make_store(tmp_path, make_info(session_id="empty"))  # same track and date
    empty.begin()
    assert empty.end("status_off") is True
    assert not empty.dir.exists() and keeper.dir.exists()  # neighbour and shared folders untouched

    lonely = make_store(tmp_path, make_info(session_id="lonely", track="monza"))
    lonely.begin()
    lonely.end("status_off")
    assert not (tmp_path / "practice" / "2026-11-28" / "monza").exists()
    assert (tmp_path / "practice" / "2026-11-28" / "spa").exists()


def test_a_session_with_only_a_restart_is_kept(tmp_path):
    store = make_store(tmp_path)
    store.begin()
    store.note_restart()
    assert store.end("status_off") is False and store.dir.exists()


def test_existing_lap_files_are_never_overwritten(tmp_path):
    store = make_store(tmp_path)
    store.begin()
    existing = store.dir / "lap_001.json"
    existing.write_text("precious")
    saved = store.save_lap(kept_results(1)[0])
    assert saved.name == "lap_002.json"
    assert existing.read_text() == "precious"


def test_same_session_dir_is_never_reused(tmp_path):
    make_store(tmp_path).begin()
    with pytest.raises(FileExistsError):
        make_store(tmp_path).begin()


def test_crash_during_a_lap_write_leaves_session_consistent(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.begin()
    laps = kept_results(2)
    store.save_lap(laps[0])

    real_fsync = os.fsync
    monkeypatch.setattr(jw.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(errno.EIO, "x")))
    with pytest.raises(OSError):
        store.save_lap(laps[1])
    monkeypatch.setattr(jw.os, "fsync", real_fsync)

    assert [p.name for p in lap_files(store.dir)] == ["lap_001.json"]
    assert [e["file"] for e in load(store.session_path)["laps"]] == ["lap_001.json"]
    assert leftovers(store.dir) == []
    assert store.save_lap(laps[1]).name == "lap_002.json"  # and recording can continue
