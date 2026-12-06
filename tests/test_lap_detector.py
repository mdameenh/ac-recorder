import pytest

from recorder.config import Config
from recorder.lap_detector import (
    LapDetector,
    REQUIRED_CHANNELS,
    format_lap_time,
    missing_required_channels,
)

from stream import Stream, drive, feed

LAP = 90_000
TICKS_PER_LAP = LAP // 50  # 1800


def detector(**cfg):
    return LapDetector(Config(**cfg))


def laps_of(results, kept=None):
    return [r for r in results if kept is None or r.kept == kept]


def test_clean_laps_are_kept_once_with_correct_times_and_numbers():
    s, det = Stream(LAP), detector()
    results = feed(det, drive(s, 3 * TICKS_PER_LAP + 10))  # three full laps + a bit
    assert [r.number for r in results] == [1, 2, 3]
    assert all(r.kept and r.reason is None for r in results)
    assert [r.lap_time_ms for r in results] == [LAP] * 3
    assert all(r.run == 1 for r in results)
    # lap 1's samples end one period before the line; later laps also contain the crossing sample
    assert len(results[0].samples) == TICKS_PER_LAP - 1
    assert len(results[1].samples) == TICKS_PER_LAP
    assert all(x["lap_count"] == results[1].number - 1 for x in results[1].samples)


def test_each_lap_is_reported_exactly_once():
    s, det = Stream(LAP), detector()
    seen = feed(det, drive(s, 5 * TICKS_PER_LAP + 10))
    assert len({(r.run, r.number) for r in seen}) == len(seen) == 5


def test_samples_are_in_order_and_belong_to_one_lap():
    s, det = Stream(LAP), detector()
    results = feed(det, drive(s, 2 * TICKS_PER_LAP + 5))
    times = [x["lap_time_ms"] for x in results[1].samples]
    assert times == sorted(times) and times[0] == 0 and times[-1] == LAP - 50


def test_joining_mid_lap_is_a_partial_lap_and_is_discarded():
    s = Stream(LAP, counter=3, t0=40_000, spawn=40_000)
    results = feed(detector(), drive(s, 2 * TICKS_PER_LAP))
    assert results[0].reason == "partial_lap" and not results[0].kept
    assert "40050 ms into the lap" in results[0].detail and results[0].number == 4
    assert results[1].kept and results[1].number == 5


def test_a_lap_whose_first_sample_comes_a_second_or_two_late_is_kept():
    # real game: the standing-start lap 1 was first seen 1923 ms in
    s = Stream(LAP, t0=1_900, spawn=1_900)
    first = feed(detector(), drive(s, 2 * TICKS_PER_LAP))[0]
    assert first.kept and first.number == 1 and first.lap_time_ms == LAP
    assert first.evidence["quality"]["start_offset_ms"] == 1_950


def test_out_lap_and_in_lap_in_pit_lane_are_discarded():
    s, det = Stream(LAP), detector()
    in_pit = lambda i: {"in_pit_lane": True} if i < 400 or i > 2 * TICKS_PER_LAP + 100 else {}
    # lap 1: leaves the pit lane at the start (out-lap); lap 2 clean; lap 3 enters the pit lane
    results = feed(det, drive(s, 3 * TICKS_PER_LAP + 200, in_pit))
    assert [(r.number, r.kept, r.reason) for r in results[:3]] == [
        (1, False, "pit_lane"),
        (2, True, None),
        (3, False, "pit_lane"),
    ]


def test_pit_box_flag_alone_discards_the_lap():
    s = Stream(LAP)
    results = feed(detector(), drive(s, TICKS_PER_LAP + 5, lambda i: {"in_pit": True} if i == 900 else {}))
    assert results[0].reason == "pit_lane"


def test_track_limit_heuristic_uses_threshold_and_records_evidence():
    for tyres, kept in [(0, True), (2, True), (3, False), (4, False)]:
        s = Stream(LAP)
        results = feed(detector(), drive(s, TICKS_PER_LAP + 5,
                                         lambda i, tyres=tyres: {"tyres_out": tyres} if 500 < i < 520 else {}))
        assert results[0].kept is kept
        assert results[0].evidence["max_tyres_out"] == tyres
        if not kept:
            assert results[0].reason == "track_limits"


def test_threshold_is_configurable():
    s = Stream(LAP)
    results = feed(detector(max_tyres_out=0), drive(s, TICKS_PER_LAP + 5,
                                                     lambda i: {"tyres_out": 1} if i == 700 else {}))
    assert results[0].reason == "track_limits"


def test_penalty_added_during_lap_discards_but_carried_over_penalty_does_not():
    s = Stream(LAP)
    added = feed(detector(), drive(s, TICKS_PER_LAP + 5,
                                   lambda i: {"penalty_time_s": 5.0 if i > 800 else 0.0}))
    assert added[0].reason == "penalty" and added[0].evidence["penalty_added_s"] == 5.0
    s = Stream(LAP)
    carried = feed(detector(), drive(s, TICKS_PER_LAP + 5, lambda i: {"penalty_time_s": 5.0}))
    assert carried[0].kept and carried[0].evidence["penalty_added_s"] == 0.0


def test_the_game_resetting_its_timer_just_before_the_counter_does_not_discard_the_lap():
    # real game: the last sample of lap 4 read 119576 -> 0 ms, lap 5 read 132150 -> 4 ms
    for early in (1, 2):
        s = Stream(LAP, early_reset=early)
        results = feed(detector(), drive(s, 3 * TICKS_PER_LAP + 10))
        assert [r.kept for r in results] == [True, True, True], [r.describe() for r in results]
        for r in results:
            times = [x["lap_time_ms"] for x in r.samples]
            assert times == sorted(times) and times[-1] >= LAP - 3 * 50  # skewed tail removed
            assert r.lap_time_ms == LAP


def test_a_timer_still_high_from_the_previous_lap_at_the_start_is_trimmed():
    s = Stream(LAP)
    samples = drive(s, 2 * TICKS_PER_LAP + 10)
    second_lap_start = TICKS_PER_LAP  # the sample on which the counter increments
    samples[second_lap_start] = {**samples[second_lap_start], "lap_time_ms": LAP}  # not yet reset
    results = feed(detector(), samples)
    assert results[1].kept and results[1].samples[0]["lap_time_ms"] < 1_000


def test_holes_jumps_and_stalls_do_not_discard_a_lap_the_game_timed():
    s = Stream(LAP)
    samples = drive(s, TICKS_PER_LAP + 5)
    del samples[1000:1060]  # 3 s without samples (recorder stalled or game hitch)
    samples[1100] = {**samples[1100], "spline_position": 0.05}  # a position glitch
    lap = feed(detector(), samples)[0]
    assert lap.kept and lap.lap_time_ms == LAP
    assert lap.evidence["quality"]["max_sample_gap_ms"] == 3_050  # evidence, not a verdict


def test_repeated_game_timer_values_are_tolerated():
    s = Stream(LAP)
    samples = drive(s, TICKS_PER_LAP + 5)
    for i in range(100, 1700, 10):  # the game's graphics page had not updated between two reads
        samples[i] = {**samples[i], "lap_time_ms": samples[i - 1]["lap_time_ms"]}
    assert feed(detector(), samples)[0].kept


def test_too_short_laps_are_discarded():
    s = Stream(8_000)
    results = feed(detector(), drive(s, 400))
    assert results and all(r.reason == "too_short" for r in results)


def test_last_lap_time_arriving_late_is_still_matched():
    s = Stream(LAP, last_lag=2)
    results = feed(detector(), drive(s, 2 * TICKS_PER_LAP + 20))
    assert [r.kept for r in results] == [True, True]
    assert results[1].lap_time_ms == LAP


def test_stale_lap_time_is_not_attributed_to_the_wrong_lap():
    s = Stream([LAP, 85_000], last_lag=10)  # lap 2's time arrives after we stop waiting
    results = feed(detector(), drive(s, 2 * TICKS_PER_LAP + 60))
    second = results[1]
    assert not second.kept and second.reason == "lap_time_mismatch"


def test_missing_last_lap_time_discards_with_no_lap_time():
    s = Stream(LAP, last_lag=50)  # never arrives within the wait window; first lap has no previous
    results = feed(detector(), drive(s, TICKS_PER_LAP + 60))
    assert results[0].reason == "no_lap_time" and results[0].lap_time_ms is None


def test_null_required_signal_discards_lap():
    s = Stream(LAP)
    results = feed(detector(), drive(s, TICKS_PER_LAP + 5,
                                     lambda i: {"lap_time_ms": None} if i == 300 else {}))
    assert results[0].reason == "missing_signals"


def test_samples_with_null_lap_counter_are_skipped_and_flag_the_lap():
    s = Stream(LAP)
    results = feed(detector(), drive(s, TICKS_PER_LAP + 5,
                                     lambda i: {"lap_count": None} if i == 300 else {}))
    assert results[0].reason == "missing_signals"


def test_counter_reset_discards_the_lap_in_progress():
    s = Stream(LAP, counter=4)
    samples = drive(s, 600)
    s2 = Stream(LAP, counter=0)
    samples += drive(s2, 100)
    results = feed(detector(), samples)
    assert results[0].reason == "counter_reset" and results[0].number == 5


def test_counter_jump_discards():
    s = Stream(LAP, counter=1)
    samples = drive(s, 100) + drive(Stream(LAP, counter=4), 10)
    assert feed(detector(), samples)[0].reason == "counter_jump"


def test_reset_aborts_the_lap_in_progress_and_starts_a_new_run():
    s, det = Stream(LAP), detector()
    feed(det, drive(s, 1000))
    aborted = det.reset("session_restart", new_run=True)
    assert [(r.reason, r.kept, r.run) for r in aborted] == [("session_restart", False, 1)]
    assert det.reset("session_ended") == []  # nothing in progress any more
    s2 = Stream(LAP)
    results = feed(det, drive(s2, TICKS_PER_LAP + 5))
    assert results[0].kept and results[0].run == 2


def test_reset_right_after_a_lap_finishes_still_accounts_for_that_lap():
    s, det = Stream(LAP, last_lag=5), detector()
    samples = drive(s, TICKS_PER_LAP + 1)  # the crossing sample was just observed
    feed(det, samples)
    results = det.reset("session_ended")
    reasons = [(r.number, r.reason) for r in results]
    assert (1, "no_lap_time") in reasons and (2, "session_ended") in reasons


def test_evidence_records_whether_game_best_improved():
    s = Stream([90_000, 91_000, 89_000])
    results = feed(detector(), drive(s, 3 * TICKS_PER_LAP + 100))
    assert [r.evidence["game_best_improved"] for r in results[:3]] == [True, False, True]


def test_sector_times_are_captured_as_reported():
    s = Stream(LAP)
    results = feed(detector(), drive(s, 2 * TICKS_PER_LAP + 10))
    assert results[1].sector_times_ms == Stream.sector_times(LAP) == [29_000, 31_000, 30_000]
    assert sum(results[1].sector_times_ms) == LAP


def test_final_sector_time_arriving_late_is_still_matched():
    s = Stream(LAP, sector_lag=3)
    results = feed(detector(), drive(s, 2 * TICKS_PER_LAP + 10))
    assert results[1].kept and results[1].sector_times_ms == [29_000, 31_000, 30_000]


def test_a_sector_reading_that_never_updates_is_null_not_a_stale_guess():
    s = Stream(LAP, sector_lag=50)  # sector times effectively never arrive in time
    results = feed(detector(), drive(s, 2 * TICKS_PER_LAP + 10))
    assert results[1].kept  # lap itself is unaffected
    assert results[1].sector_times_ms[-1] is None


def test_works_at_a_lower_sample_rate():
    s = Stream(LAP, period=200)
    det = LapDetector(Config(sample_rate_hz=5.0))
    results = feed(det, drive(s, 3 * (LAP // 200) + 5))
    assert [r.kept for r in results] == [True, True, True]


def test_describe_and_format():
    assert format_lap_time(98_412) == "1:38.412"
    assert format_lap_time(None) == "--:--.---"
    s = Stream(LAP)
    kept = feed(detector(), drive(s, TICKS_PER_LAP + 5))[0]
    assert "kept" in kept.describe() and "1:30.000" in kept.describe()
    s = Stream(LAP)
    dropped = feed(detector(), drive(s, TICKS_PER_LAP + 5, lambda i: {"tyres_out": 4}))[0]
    assert "discarded: track_limits" in dropped.describe()


def test_required_channel_check():
    assert missing_required_channels(REQUIRED_CHANNELS) == []
    assert missing_required_channels(["lap_count"]) != []


def test_config_validation_for_policy_fields():
    for bad in (dict(max_tyres_out=5), dict(max_start_offset_ms=-1), dict(min_lap_time_ms=-1),
                dict(lap_time_wait_ticks=-1)):
        with pytest.raises(ValueError):
            Config(**bad)
