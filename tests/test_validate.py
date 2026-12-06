import json
import shutil

import pytest

from recorder.validate import format_report, validate_tree

from data_helpers import (
    TICKS_PER_LAP,
    lap_files,
    load,
    make_info,
    record_stream,
    session_dirs,
)


@pytest.fixture
def tree(tmp_path):
    """A healthy data dir: one Practice and one Race session with 2 laps each."""
    record_stream(tmp_path, make_info("practice", "20261128T120000Z-aaaaaa"), 2 * TICKS_PER_LAP + 10)
    record_stream(tmp_path, make_info("race", "20261128T130000Z-bbbbbb", started_at="2026-11-28T13:00:00+00:00"),
                  2 * TICKS_PER_LAP + 10)
    return tmp_path


def messages(report, level="error"):
    return [i.message for i in report.issues if i.level == level]


def test_healthy_tree_has_no_errors_or_warnings(tree):
    report = validate_tree(tree)
    assert report.errors == [] and report.warnings == []
    assert len(report.sessions) == 2 and report.lap_files == 4


def test_empty_and_missing_directories(tmp_path):
    assert validate_tree(tmp_path).errors == []
    missing = validate_tree(tmp_path / "nope")
    assert missing.errors and "does not exist" in missing.errors[0].message


def test_report_lists_laps_best_and_discards(tree):
    text = format_report(validate_tree(tree))
    assert "PRACTICE" in text and "RACE" in text
    assert "lap   1  1:30.000" in text and "best" in text
    assert "discarded: session_ended" in text
    assert "4 lap file(s), 0 error(s), 0 warning(s)" in text


def test_truncated_lap_file_is_reported(tree):
    path = lap_files(session_dirs(tree)[0])[0]
    path.write_bytes(path.read_bytes()[:500])
    assert any("cannot read" in m for m in messages(validate_tree(tree)))


def test_nan_in_a_file_is_rejected(tree):
    path = lap_files(session_dirs(tree)[0])[0]
    path.write_text(path.read_text().replace('"samples":[', '"samples":[\n[0,NaN,0],', 1))
    assert any("non-standard JSON constant" in m for m in messages(validate_tree(tree)))


def test_schema_violations_are_reported(tree):
    path = lap_files(session_dirs(tree)[0])[0]
    doc = load(path)
    del doc["lap"]["lap_time_ms"]
    path.write_text(json.dumps(doc))
    assert any("schema" in m and "lap_time_ms" in m for m in messages(validate_tree(tree)))


def test_unsupported_schema_version_is_rejected(tree):
    path = lap_files(session_dirs(tree)[0])[0]
    doc = load(path)
    doc["schema_version"] = 2
    path.write_text(json.dumps(doc))
    assert any("schema_version" in m for m in messages(validate_tree(tree)))


def test_missing_and_unlisted_lap_files(tree):
    d = session_dirs(tree)[0]
    lap_files(d)[0].unlink()
    shutil.copy(lap_files(d)[0], d / "lap_009.json")
    msgs = messages(validate_tree(tree))
    assert any("missing on disk" in m for m in msgs)
    assert any("not listed in session.json" in m for m in msgs)


def test_rows_must_match_the_columns_and_time_must_increase(tree):
    d = session_dirs(tree)[0]
    path = lap_files(d)[0]
    doc = load(path)
    doc["samples"][5].pop()
    path.write_text(json.dumps(doc))
    assert any("wrong length" in m for m in messages(validate_tree(tree)))

    doc = load(lap_files(d)[1])
    doc["samples"][10][0] = doc["samples"][9][0] - 1
    lap_files(d)[1].write_text(json.dumps(doc))
    assert any("goes backwards" in m for m in messages(validate_tree(tree)))


def test_repeated_game_time_is_fine_unless_it_is_frequent(tree):
    d = session_dirs(tree)[0]
    path = lap_files(d)[0]
    doc = load(path)
    doc["samples"][10][0] = doc["samples"][9][0]  # the game timer had not updated: one repeat
    path.write_text(json.dumps(doc))
    report = validate_tree(tree)
    assert report.errors == [] and report.warnings == []

    for i in range(1, len(doc["samples"]), 2):  # half of the samples repeat: worth a warning
        doc["samples"][i][0] = doc["samples"][i - 1][0]
    path.write_text(json.dumps(doc))
    report = validate_tree(tree)
    assert report.errors == []
    assert any("repeat the previous lap time" in w for w in messages(report, "warning"))


def test_lap_time_must_agree_with_the_last_sample(tree):
    path = lap_files(session_dirs(tree)[0])[0]
    doc = load(path)
    doc["lap"]["lap_time_ms"] += 30_000
    path.write_text(json.dumps(doc))
    msgs = messages(validate_tree(tree))
    assert any("vs lap time" in m for m in msgs)
    assert any("does not match its entry" in m for m in msgs)


def test_session_block_must_match_session_json(tree):
    path = lap_files(session_dirs(tree)[0])[0]
    doc = load(path)
    doc["session"]["car"] = "other_car"
    path.write_text(json.dumps(doc))
    assert any("differs from session.json" in m for m in messages(validate_tree(tree)))


def test_wrong_folder_structure_is_reported(tree):
    practice = next(d for d in session_dirs(tree) if "practice" in d.parts[-4:])
    target = tree / "race" / "2026-11-28" / "spa" / practice.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(practice), str(target))
    assert any("does not match session type" in m for m in messages(validate_tree(tree)))

    bad_date = tree / "race" / "28-11-2026"
    bad_date.mkdir()
    shutil.move(str(tree / "race" / "2026-11-28" / "spa" / practice.name), str(bad_date / practice.name))
    msgs = messages(validate_tree(tree))
    assert any("YYYY-MM-DD" in m or "expected <type>" in m for m in msgs)


def test_duplicate_lap_ids_across_sessions_are_caught(tree):
    src = next(d for d in session_dirs(tree) if d.parts[-4] == "practice")
    copy = src.parent / "copy_of_session"
    shutil.copytree(src, copy)
    msgs = messages(validate_tree(tree))
    assert any("duplicate lap_id" in m for m in msgs)


def test_stale_temp_files_and_unfinished_sessions_are_warnings(tree):
    d = session_dirs(tree)[0]
    (d / ".lap_003.json.ab12.tmp").write_text("partial")
    doc = load(d / "session.json")
    doc["status"] = "recording"
    (d / "session.json").write_text(json.dumps(doc))
    report = validate_tree(tree)
    warnings = messages(report, "warning")
    assert any("stale temporary file" in w for w in warnings)
    assert any("still marked 'recording'" in w for w in warnings)
    assert report.errors == []


def test_practice_and_race_with_different_columns_is_flagged(tree):
    race = next(d for d in session_dirs(tree) if d.parts[-4] == "race")
    for path in lap_files(race):
        doc = load(path)
        index = doc["columns"].index("speed_kmh")
        doc["columns"][index] = "speed_other"
        path.write_text(json.dumps(doc))
    assert any("do not all use the same columns" in w for w in messages(validate_tree(tree), "warning"))


def test_invalid_session_json_is_reported(tree):
    d = session_dirs(tree)[0]
    (d / "session.json").write_text("{not json")
    assert any("cannot read" in m for m in messages(validate_tree(tree)))
    doc = {"schema_version": 1}
    (d / "session.json").write_text(json.dumps(doc))
    assert any("schema" in m for m in messages(validate_tree(tree)))
