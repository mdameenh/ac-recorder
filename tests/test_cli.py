import json

from recorder.main import main


def run(capsys, *argv):
    code = main(["--no-log-file", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_channels_lists_everything(capsys):
    code, out, _ = run(capsys, "channels")
    assert code == 0
    assert "speed_kmh" in out and "elapsed_ms" in out


def test_snapshot_simulated_has_no_player_identity(capsys):
    code, out, _ = run(capsys, "snapshot", "--simulate", "practice", "--wait", "1")
    assert code == 0
    data = json.loads(out)
    assert data["static"]["track"] == "sim_ring"
    assert data["graphics"]["session_name"] == "PRACTICE"
    assert data["layout_warnings"] == []
    assert "player" not in out.lower()


def test_sample_writes_jsonl_and_refuses_to_overwrite(capsys, tmp_path):
    target = tmp_path / "diag" / "samples.jsonl"
    code, out, _ = run(capsys, "sample", "--simulate", "race", "--seconds", "1",
                       "--rate", "10", "--groups", "core", "--out", str(target))
    assert code == 0
    assert "Sampling summary" in out
    lines = target.read_text(encoding="utf-8").splitlines()
    assert 8 <= len(lines) <= 11
    first = json.loads(lines[0])
    assert first["type"] == "race" and "speed_kmh" in first

    code, _, err = run(capsys, "sample", "--simulate", "race", "--seconds", "1", "--out", str(target))
    assert code == 2 and "overwrite" in err


def test_sample_with_no_live_session_reports_clearly(capsys):
    code, out, _ = run(capsys, "sample", "--simulate", "qualify", "--seconds", "1")
    assert code == 0 and "No samples" in out


def test_real_reader_on_non_windows_gives_a_clear_error(capsys):
    import sys

    if sys.platform == "win32":
        return
    code, _, err = run(capsys, "snapshot", "--wait", "0")
    assert code == 1 and "Windows" in err


def test_bad_config_file_is_reported(capsys, tmp_path):
    bad = tmp_path / "c.json"
    bad.write_text('{"nope": 1}', encoding="utf-8")
    code, _, err = run(capsys, "--config", str(bad), "channels")
    assert code == 2 and "Config error" in err


# -- record / validate -----------------------------------------------------------------------


def test_record_simulated_session_then_validate(capsys, tmp_path):
    # a short fake lap and a relaxed minimum lap time keep this real-time test under ~8 s
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"min_lap_time_ms": 500,
                               "log_dir": str(tmp_path / "logs")}))
    data = tmp_path / "data"
    code, out, _ = run(capsys, "--config", str(cfg), "record", "--simulate", "practice",
                       "--sim-lap-time", "2", "--seconds", "7.5", "--status-every", "0",
                       "--data-dir", str(data))
    assert code == 0, out
    assert "discarded: pit_lane" in out  # the simulated car starts in the pit lane
    assert "saved practice" in out and "Laps saved:" in out and "write errors: 0" in out

    code, out, _ = run(capsys, "validate", str(data))
    assert code == 0, out
    assert "PRACTICE" in out and "0 error(s)" in out and "lap_001.json" in out


def test_record_refuses_when_channel_groups_are_missing(capsys, tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"channel_groups": ["core"]}))
    code, _, err = run(capsys, "--config", str(cfg), "record", "--simulate", "practice",
                       "--seconds", "1", "--data-dir", str(tmp_path / "d"))
    assert code == 2 and "missing" in err


def test_record_without_a_live_session_writes_nothing(capsys, tmp_path):
    data = tmp_path / "data"
    code, out, _ = run(capsys, "record", "--simulate", "qualify", "--seconds", "1",
                       "--status-every", "0", "--data-dir", str(data))
    assert code == 0 and "Laps saved: 0" in out
    assert not data.exists() or not any(data.iterdir())


def test_validate_exit_codes(capsys, tmp_path):
    code, out, _ = run(capsys, "validate", str(tmp_path / "missing"))
    assert code == 1 and "does not exist" in out
    good = tmp_path / "empty"
    good.mkdir()
    code, out, _ = run(capsys, "validate", str(good))
    assert code == 0 and "0 session(s)" in out
