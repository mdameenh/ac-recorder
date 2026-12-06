import json
import math
from pathlib import Path

import pytest

from recorder.ac_shared_memory import AcConnection
from recorder.channels import ALL_CHANNELS, ELAPSED_MS, build_channels, channels_markdown
from recorder.config import GROUPS, Config
from recorder.runner import Runner
from recorder.session_detector import EventKind, SessionDetector
from recorder.shm_layout import AcSessionType, AcStatus
from recorder.simulator import SimulatedBackend
from recorder.telemetry_sampler import ChannelReport, SamplerStats, TelemetrySampler

from helpers import FakeClock, ScriptedBackend, make_pages

ROOT = Path(__file__).resolve().parents[1]


def by_name():
    return {ch.name: ch for ch in ALL_CHANNELS}


# -- channel registry ------------------------------------------------------------------------


def test_names_are_unique_and_groups_valid():
    names = [ch.name for ch in ALL_CHANNELS]
    assert len(names) == len(set(names))
    assert ELAPSED_MS not in names
    assert {ch.group for ch in ALL_CHANNELS} <= set(GROUPS)
    assert {ch.group for ch in ALL_CHANNELS} == set(GROUPS)  # every group has channels


def test_no_rss_specific_or_validity_or_identity_channels():
    for ch in ALL_CHANNELS:
        assert "rss" not in ch.name.lower()
        assert "valid" not in ch.name.lower()
        assert "player" not in ch.source.lower()


def test_nothing_is_claimed_verified_yet():
    assert not any(ch.verified for ch in ALL_CHANNELS)


def test_build_channels_filters_by_group_and_rejects_unknown():
    core = build_channels(["core"])
    assert core and {c.group for c in core} == {"core"}
    with pytest.raises(ValueError):
        build_channels(["nope"])


def test_gear_conversion_and_values():
    pages = make_pages(gear=0)
    ch = by_name()
    assert ch["gear"].getter(pages) == -1  # reverse
    pages.physics.gear = 1
    assert ch["gear"].getter(pages) == 0  # neutral
    pages.physics.gear = 4
    assert ch["gear"].getter(pages) == 3
    assert ch["speed_kmh"].getter(pages) == pytest.approx(120.5)
    assert ch["throttle"].getter(pages) == pytest.approx(0.8)


def test_unavailable_values_are_null_not_zero():
    ch = by_name()
    pages = make_pages()
    pages.physics.speedKmh = float("nan")
    pages.graphics.iLastTime = 0
    pages.graphics.iBestTime = 2**31 - 1
    pages.graphics.lastSectorTime = 0
    pages.static.trackSPlineLength = 0.0
    assert ch["speed_kmh"].getter(pages) is None
    assert ch["last_lap_time_ms"].getter(pages) is None
    assert ch["best_lap_time_ms"].getter(pages) is None
    assert ch["last_sector_time_ms"].getter(pages) is None
    assert ch["track_distance_m"].getter(pages) is None


def test_a_genuine_zero_stays_zero():
    ch = by_name()
    pages = make_pages(brake=0.0, gas=0.0)
    assert ch["brake"].getter(pages) == 0.0
    assert ch["throttle"].getter(pages) == 0.0
    assert ch["lap_count"].getter(pages) == 0


def test_valid_lap_times_pass_through():
    ch = by_name()
    pages = make_pages()
    pages.graphics.iLastTime = 91234
    assert ch["last_lap_time_ms"].getter(pages) == 91234


def test_per_wheel_channels_use_fl_fr_rl_rr_order():
    ch = by_name()
    pages = make_pages()
    for i, v in enumerate((10.0, 20.0, 30.0, 40.0)):
        pages.physics.wheelsPressure[i] = v
    for w, v in zip(("fl", "fr", "rl", "rr"), (10.0, 20.0, 30.0, 40.0)):
        assert ch[f"tyre_pressure_{w}_psi"].getter(pages) == v


def test_track_distance_combines_spline_position_and_length():
    pages = make_pages()  # position 0.25, length 5793
    assert by_name()["track_distance_m"].getter(pages) == pytest.approx(1448.25)


def test_booleans():
    pages = make_pages()
    pages.graphics.isInPit = 1
    assert by_name()["in_pit"].getter(pages) is True
    assert by_name()["in_pit_lane"].getter(pages) is False


def test_checked_in_channel_docs_match_the_registry():
    doc = (ROOT / "docs" / "channels.md").read_text(encoding="utf-8")
    assert doc == channels_markdown(), "regenerate with: python -m recorder.main channels --markdown"


# -- sampler ---------------------------------------------------------------------------------


def test_sample_has_elapsed_first_and_all_selected_channels():
    sampler = TelemetrySampler(build_channels(["core", "lap"]))
    sample = sampler.sample(make_pages(), 123.4)
    assert list(sample.values)[0] == ELAPSED_MS
    assert sample.values[ELAPSED_MS] == 123
    assert list(sample.values) == sampler.channel_names
    json.loads(sample.to_json())  # serialisable


def test_all_samples_are_strict_json_even_with_bad_floats():
    sampler = TelemetrySampler(build_channels())
    pages = make_pages(speed=float("inf"))
    pages.physics.wheelLoad[0] = float("nan")
    text = sampler.sample(pages, 0).to_json()
    assert "NaN" not in text and "Infinity" not in text
    json.loads(text, parse_constant=lambda c: pytest.fail(f"non-standard constant {c}"))


def test_a_failing_channel_becomes_null_and_does_not_stop_sampling():
    from dataclasses import replace

    broken = replace(by_name()["rpm"], getter=lambda p: 1 / 0)
    sampler = TelemetrySampler([broken, by_name()["speed_kmh"]])
    sample = sampler.sample(make_pages(), 0)
    assert sample.values["rpm"] is None
    assert sample.values["speed_kmh"] == pytest.approx(120.5)


# -- stats and report ------------------------------------------------------------------------


def test_stats_measure_rate_staleness_and_size():
    from recorder.telemetry_sampler import Sample

    stats = SamplerStats()
    for i in range(11):
        # graphics packet only advances every other sample (a slower page)
        stats.record(Sample({"a": 1}, i, i // 2), t=i * 0.05)
    s = stats.summary()
    assert s["samples"] == 11
    assert s["effective_hz"] == pytest.approx(20.0)
    assert s["interval_ms_mean"] == pytest.approx(50.0)
    assert s["stale_physics_samples"] == 0
    assert s["stale_graphics_samples"] == 5
    assert s["json_bytes_per_sample"] == pytest.approx(len('{"a":1}') + 1)


def test_break_sequence_prevents_cross_gap_comparison():
    from recorder.telemetry_sampler import Sample

    stats = SamplerStats()
    stats.record(Sample({"a": 1}, 1, 1), t=0.0)
    stats.break_sequence()
    stats.record(Sample({"a": 1}, 1, 1), t=100.0)
    assert stats.summary()["interval_ms_max"] == 0.0
    assert stats.stale_physics == 0


def test_channel_report_verdicts():
    from recorder.telemetry_sampler import Sample

    report = ChannelReport(["always_null", "constant", "varies"])
    for i in range(30):
        report.add(Sample({"always_null": None, "constant": 5, "varies": i}, 0, 0))
    verdicts = {r["channel"]: r["verdict"] for r in report.rows()}
    assert verdicts == {"always_null": "ALL NULL", "constant": "constant", "varies": "varies"}
    assert "ALL NULL" in report.format_table()


# -- runner ----------------------------------------------------------------------------------


class SimClock:
    """One clock shared by the loop, the connection and the simulated game; sleep advances it."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


def build_runner(scenario, *, config=None, groups=("core", "lap"), **sim_kwargs):
    config = config or Config()
    clock = SimClock()
    backend = SimulatedBackend(scenario, clock=clock, **sim_kwargs)
    connection = AcConnection(
        backend,
        reconnect_interval_s=config.reconnect_interval_s,
        stale_timeout_s=config.stale_timeout_s,
        clock=clock,
    )
    detector = SessionDetector(config)
    sampler = TelemetrySampler(build_channels(groups))
    events, samples = [], []
    runner = Runner(
        connection,
        detector,
        config,
        sampler=sampler,
        on_event=events.append,
        on_sample=lambda s, info: samples.append((s, info)),
        clock=clock,
        sleep=clock.sleep,
    )
    return runner, events, samples


def test_samples_at_20_hz_with_correct_classification():
    runner, events, samples = build_runner("practice")
    stats = runner.run(max_seconds=10.0)
    assert EventKind.SESSION_STARTED in [e.kind for e in events]
    assert 195 <= len(samples) <= 201
    summary = stats.summary()
    assert summary["effective_hz"] == pytest.approx(20.0, abs=0.2)
    assert summary["skipped_ticks"] == 0
    assert all(info.category == "practice" for _, info in samples)
    elapsed = [s.values[ELAPSED_MS] for s, _ in samples]
    assert elapsed == sorted(elapsed) and elapsed[0] == 0
    assert elapsed[1] - elapsed[0] == pytest.approx(50, abs=1)


def test_sample_rate_is_configurable():
    runner, _, samples = build_runner("race", config=Config(sample_rate_hz=5.0))
    runner.run(max_seconds=10.0)
    assert 49 <= len(samples) <= 51
    assert all(info.category == "race" for _, info in samples)


def test_unrecorded_modes_produce_no_samples():
    runner, events, samples = build_runner("qualify")
    runner.run(max_seconds=5.0)
    assert samples == []
    assert EventKind.SESSION_IGNORED in [e.kind for e in events]
    assert EventKind.SESSION_STARTED not in [e.kind for e in events]


def test_game_exit_is_detected_and_sampling_stops():
    runner, events, samples = build_runner("exit", exit_after_s=5.0)
    runner.run(max_seconds=15.0)
    kinds = [e.kind for e in events]
    assert EventKind.GAME_DISCONNECTED in kinds
    assert EventKind.SESSION_ENDED in kinds
    last_t = samples[-1][0].values[ELAPSED_MS]
    assert last_t <= 5000 + 100  # nothing sampled after the game exited


def test_session_restart_is_reported_and_elapsed_time_resets():
    runner, events, samples = build_runner("restart", lap_time_s=10.0, restart_after_s=15.0)
    runner.run(max_seconds=20.0)
    assert EventKind.SESSION_RESTARTED in [e.kind for e in events]
    elapsed = [s.values[ELAPSED_MS] for s, _ in samples]
    assert any(b < a for a, b in zip(elapsed, elapsed[1:])), "elapsed_ms should restart at 0"
    assert len({info.session_id for _, info in samples}) == 1  # same session id


def test_loop_skips_instead_of_bursting_when_it_falls_behind():
    clock = FakeClock(0.0)
    backend = ScriptedBackend()
    backend.set_pages(make_pages())
    config = Config()
    connection = AcConnection(backend, clock=clock)
    detector = SessionDetector(config)
    samples = []
    pause = {"done": False}

    def sleep(dt):
        clock.advance(dt)

    def on_sample(s, info):
        samples.append(s)
        if len(samples) == 5 and not pause["done"]:
            pause["done"] = True
            clock.advance(1.0)  # a 1 s stall (20 ticks)

    runner = Runner(
        connection, detector, config,
        sampler=TelemetrySampler(build_channels(["core"])),
        on_sample=on_sample, clock=clock, sleep=sleep,
    )
    stats = runner.run(max_seconds=3.0)
    assert stats.skipped_ticks >= 15
    assert len(samples) < 50  # a burst of catch-up samples would give ~60


def test_events_without_sampler_still_work():
    clock = SimClock()
    connection = AcConnection(SimulatedBackend("practice", clock=clock), clock=clock)
    runner = Runner(connection, SessionDetector(Config()), Config(), clock=clock, sleep=clock.sleep)
    stats = runner.run(max_seconds=1.0)
    assert stats.count == 0


# -- config ----------------------------------------------------------------------------------


def test_config_defaults_and_validation():
    c = Config()
    assert c.sample_rate_hz == 20.0 and c.sample_period_s == pytest.approx(0.05)
    for bad in (dict(sample_rate_hz=0), dict(sample_rate_hz=500), dict(channel_groups=("x",)),
                dict(channel_groups=()), dict(log_level="LOUD"), dict(stale_timeout_s=0)):
        with pytest.raises(ValueError):
            Config(**bad)


def test_config_from_dict_rejects_unknown_keys_and_applies_overrides():
    with pytest.raises(ValueError):
        Config.from_dict({"sample_rate": 10})
    c = Config.from_dict({"sample_rate_hz": 10, "channel_groups": ["core"]})
    assert c.sample_rate_hz == 10 and c.channel_groups == ("core",)
    assert c.with_overrides(sample_rate_hz=None, log_level="DEBUG").log_level == "DEBUG"
