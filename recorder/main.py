"""Command line for the recorder.

    python -m recorder.main record   [--data-dir DIR] [--seconds N]   record laps (R-01..R-04)
    python -m recorder.main validate [DIR]                             check files, list laps (R-05)
    python -m recorder.main monitor  [--seconds N]                     connection + classification
    python -m recorder.main sample   [--seconds N] [--rate HZ] [--groups core,tyres] [--out FILE]
    python -m recorder.main snapshot                                   key values, once
    python -m recorder.main channels [--markdown]

Add ``--simulate practice|race|qualify|restart|exit`` to run against a fake game (any OS; the
real reader is Windows only).
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import sys
import time
from pathlib import Path
from typing import Callable, Optional

from recorder.ac_shared_memory import AcConnection, AcPages, MemoryBackend, WindowsBackend
from recorder.channels import ALL_CHANNELS, build_channels, channels_markdown
from recorder.config import GROUPS, Config
from recorder.json_writer import sweep_stale_temp_files
from recorder.lap_detector import format_lap_time
from recorder.recording import LapRecorder
from recorder.runner import Runner
from recorder.session_detector import SessionDetector, SessionInfo, session_type_name
from recorder.shm_layout import AcStatus
from recorder.simulator import SCENARIOS, SimulatedBackend
from recorder.telemetry_sampler import ChannelReport, Sample, TelemetrySampler
from recorder.validate import format_report, validate_tree

log = logging.getLogger("recorder")


# -- setup ------------------------------------------------------------------------------------


def setup_logging(config: Config, *, to_file: bool = True) -> None:
    root = logging.getLogger()
    root.setLevel(config.log_level.upper())
    for handler in list(root.handlers):
        root.removeHandler(handler)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(fmt)
    root.addHandler(console)
    if to_file:
        log_dir = Path(config.log_dir)
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_dir / "recorder.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
        )
        root.addHandler(file_handler)


def make_backend(args: argparse.Namespace) -> MemoryBackend:
    if args.simulate:
        kwargs: dict = {}
        if getattr(args, "sim_lap_time", None):
            kwargs["lap_time_s"] = args.sim_lap_time
        if getattr(args, "sim_start_offset", None):
            kwargs["start_offset_s"] = args.sim_start_offset
        if getattr(args, "sim_cut_laps", None):
            kwargs["cut_laps"] = [int(x) for x in args.sim_cut_laps.split(",")]
        return SimulatedBackend(args.simulate, **kwargs)
    return WindowsBackend()


def make_stack(
    args: argparse.Namespace, config: Config
) -> tuple[AcConnection, SessionDetector]:
    connection = AcConnection(
        make_backend(args),
        reconnect_interval_s=config.reconnect_interval_s,
        stale_timeout_s=config.stale_timeout_s,
    )
    return connection, SessionDetector(config)


# -- commands ---------------------------------------------------------------------------------


def cmd_channels(args: argparse.Namespace, config: Config) -> int:
    if args.markdown:
        sys.stdout.write(channels_markdown())
        return 0
    width = max(len(ch.name) for ch in ALL_CHANNELS)
    print(f"{'channel'.ljust(width)}  {'group':<9} source")
    for ch in ALL_CHANNELS:
        print(f"{ch.name.ljust(width)}  {ch.group:<9} {ch.source}  [{ch.unit}]")
    print(f"\n{len(ALL_CHANNELS)} channels + elapsed_ms. Groups: {', '.join(GROUPS)}")
    return 0


def _status_line(pages: Optional[AcPages], detector: SessionDetector) -> str:
    if pages is None:
        return "waiting for Assetto Corsa (shared memory not available)"
    info = detector.info
    status = detector.status.name
    if info is None:
        return f"[{status}] no active session"
    where = info.track + (f"/{info.layout}" if info.layout else "")
    kind = info.category or f"not recorded ({info.raw_type_name})"
    return (
        f"[{status}] {kind} | {where} | {info.car} | "
        f"{pages.physics.speedKmh:6.1f} km/h  {pages.physics.rpms:5d} rpm  "
        f"gear {pages.physics.gear - 1:2d} | lap {pages.graphics.completedLaps}"
    )


def cmd_monitor(args: argparse.Namespace, config: Config) -> int:
    connection, detector = make_stack(args, config)
    last_print = [0.0]

    def on_tick(pages: Optional[AcPages], det: SessionDetector) -> None:
        now = time.monotonic()
        if now - last_print[0] >= args.status_every:
            last_print[0] = now
            print(_status_line(pages, det), flush=True)

    runner = Runner(connection, detector, config, period_s=0.2, on_tick=on_tick)
    print("Monitoring. Press Ctrl+C to stop.", flush=True)
    try:
        runner.run(max_seconds=args.seconds)
    except KeyboardInterrupt:
        pass
    finally:
        connection.close()
    return 0


class _JsonlSink:
    """Diagnostic output only (the per-lap JSON files come with R-03/R-04). Never overwrites."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("x", encoding="utf-8")  # 'x': fail if the file exists

    def write(self, sample: Sample, info: SessionInfo) -> None:
        line = {"session_id": info.session_id, "type": info.category, **sample.values}
        self._fh.write(json.dumps(line, separators=(",", ":")) + "\n")

    def close(self) -> None:
        self._fh.close()


def cmd_sample(args: argparse.Namespace, config: Config) -> int:
    config = config.with_overrides(
        sample_rate_hz=args.rate,
        channel_groups=tuple(args.groups.split(",")) if args.groups else None,
    )
    sink: Optional[_JsonlSink] = None
    if args.out:
        try:
            sink = _JsonlSink(Path(args.out))
        except FileExistsError:
            print(f"Refusing to overwrite existing file: {args.out}", file=sys.stderr)
            return 2

    channels = build_channels(config.channel_groups)
    sampler = TelemetrySampler(channels)
    report = ChannelReport(sampler.channel_names)
    connection, detector = make_stack(args, config)

    def on_sample(sample: Sample, info: SessionInfo) -> None:
        report.add(sample)
        if sink:
            sink.write(sample, info)

    runner = Runner(connection, detector, config, sampler=sampler, on_sample=on_sample)
    print(
        f"Sampling {len(channels)} channels at {config.sample_rate_hz:g} Hz "
        "during live Practice/Race sessions. Press Ctrl+C to stop.",
        flush=True,
    )
    try:
        stats = runner.run(max_seconds=args.seconds)
    except KeyboardInterrupt:
        stats = runner.stats
    finally:
        connection.close()
        if sink:
            sink.close()

    summary = stats.summary()
    print("\n== Sampling summary ==")
    for key, value in summary.items():
        print(f"{key:>26}: {value}")
    if summary["samples"]:
        per_lap_mb = summary["json_bytes_per_sample"] * config.sample_rate_hz * 90 / 1e6
        print(f"{'approx MB per 90 s lap':>26}: {per_lap_mb:.2f}")
        print("\n== Channel report ==")
        print(report.format_table())
    else:
        print("\nNo samples: no live Practice or Race session was seen.")
    return 0


def cmd_record(args: argparse.Namespace, config: Config) -> int:
    config = config.with_overrides(data_dir=args.data_dir, sample_rate_hz=args.rate)
    data_dir = Path(config.data_dir)
    sampler = TelemetrySampler(build_channels(config.channel_groups))

    def on_result(result, path, store) -> None:
        when = f"lap {result.number:>3}  {format_lap_time(result.lap_time_ms)}"
        if result.kept:
            if path is None:
                print(f"{when}  KEPT BUT NOT SAVED - see the log", flush=True)
            else:
                try:
                    shown = path.relative_to(data_dir)
                except ValueError:
                    shown = path
                print(f"{when}  saved {shown}", flush=True)
        else:
            extra = f" ({result.detail})" if result.detail else ""
            print(f"{when}  discarded: {result.reason}{extra}", flush=True)

    try:
        recorder = LapRecorder(config, data_dir, sampler.channel_names, on_result=on_result)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    removed = sweep_stale_temp_files(data_dir)
    if removed:
        print(f"Removed {removed} stale temporary file(s) from an interrupted write.")

    connection, detector = make_stack(args, config)
    last_print = [time.monotonic()]

    def on_tick(pages: Optional[AcPages], det: SessionDetector) -> None:
        now = time.monotonic()
        if args.status_every > 0 and now - last_print[0] >= args.status_every:
            last_print[0] = now
            print(_status_line(pages, det), flush=True)

    runner = Runner(
        connection, detector, config, sampler=sampler,
        on_event=recorder.on_event, on_sample=recorder.on_sample, on_tick=on_tick,
    )
    print(
        f"Recording Practice/Race laps to {data_dir.resolve()} at {config.sample_rate_hz:g} Hz. "
        "Press Ctrl+C to stop.",
        flush=True,
    )
    try:
        runner.run(max_seconds=args.seconds)
    except KeyboardInterrupt:
        pass
    finally:
        recorder.close()
        connection.close()
    health = runner.stats.summary()
    print(
        f"\nStopped. Laps saved: {recorder.kept}, discarded: {recorder.discarded}, "
        f"write errors: {recorder.write_errors}."
    )
    if health["samples"]:
        print(
            f"Sampling health: {health['effective_hz']} Hz effective, longest gap "
            f"{health['interval_ms_max']} ms, skipped ticks {health['skipped_ticks']}, "
            f"repeated game-timer samples {health['stale_graphics_samples']} of {health['samples']}."
        )
    if recorder.write_errors:
        print("Some laps could not be written; check logs/recorder.log.", file=sys.stderr)
    return 1 if recorder.write_errors else 0


def cmd_validate(args: argparse.Namespace, config: Config) -> int:
    report = validate_tree(args.data_dir or config.data_dir)
    print(format_report(report))
    return 1 if report.errors else 0


def _snapshot_dict(pages: AcPages) -> dict:
    """Key values for comparing with the game. Player identity is never included."""
    st, gr, ph = pages.static, pages.graphics, pages.physics
    return {
        "static": {
            "sm_version": pages.sm_version,
            "ac_version": pages.ac_version,
            "car": pages.car,
            "track": pages.track,
            "layout": pages.layout,
            "track_length_m": pages.track_length_m,
            "sector_count": st.sectorCount,
            "max_rpm": st.maxRpm,
            "max_fuel_l": round(st.maxFuel, 2),
        },
        "graphics": {
            "status": AcStatus(gr.status).name if gr.status in iter(AcStatus) else gr.status,
            "session_raw": gr.session,
            "session_name": session_type_name(gr.session),
            "completed_laps": gr.completedLaps,
            "current_time_ms": gr.iCurrentTime,
            "last_time_ms": gr.iLastTime,
            "best_time_ms": gr.iBestTime,
            "sector_index": gr.currentSectorIndex,
            "is_in_pit": gr.isInPit,
            "is_in_pit_lane": gr.isInPitLane,
            "spline_position": round(gr.normalizedCarPosition, 5),
            "distance_traveled": round(gr.distanceTraveled, 2),
            "session_time_left": round(gr.sessionTimeLeft, 2),
        },
        "physics": {
            "speed_kmh": round(ph.speedKmh, 2),
            "rpm": ph.rpms,
            "gear_raw": ph.gear,
            "throttle": round(ph.gas, 3),
            "brake": round(ph.brake, 3),
            "steer_angle": round(ph.steerAngle, 4),
            "fuel": round(ph.fuel, 2),
            "tyres_out": ph.numberOfTyresOut,
        },
        "layout_warnings": pages.layout_warnings(),
    }


def cmd_snapshot(args: argparse.Namespace, config: Config) -> int:
    connection, _ = make_stack(args, config)
    deadline = time.monotonic() + args.wait
    pages: Optional[AcPages] = None
    try:
        while pages is None and time.monotonic() < deadline:
            pages = connection.poll()
            if pages is None:
                time.sleep(0.25)
    finally:
        connection.close()
    if pages is None:
        print(
            "Could not open Assetto Corsa shared memory. Is the game running and a session "
            "loaded (on track, not just in the menu)?",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(_snapshot_dict(pages), indent=2))
    return 0


# -- entry point ------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="recorder", description=__doc__.split("\n")[0])
    parser.add_argument("--config", help="path to a JSON config file")
    parser.add_argument("--log-level", help="DEBUG, INFO, WARNING, ...")
    parser.add_argument("--no-log-file", action="store_true", help="log to the console only")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--simulate", choices=SCENARIOS, help="use a fake game instead of the real one"
        )

    p = sub.add_parser("record", help="record Practice/Race laps to JSON files")
    add_common(p)
    p.add_argument("--data-dir", help="where to write laps (default: data)")
    p.add_argument("--rate", type=float, help="sampling rate in Hz (default 20)")
    p.add_argument("--seconds", type=float, help="stop after this many seconds")
    p.add_argument("--status-every", type=float, default=15.0,
                   help="status line interval in seconds (0 = off)")
    p.add_argument("--sim-lap-time", type=float, default=12.0, help="(simulator) lap time in s")
    p.add_argument("--sim-start-offset", type=float, default=0.0,
                   help="(simulator) spawn this many seconds round the lap")
    p.add_argument("--sim-cut-laps", help="(simulator) completed-lap counters that run wide, e.g. 2,3")
    p.set_defaults(func=cmd_record)

    p = sub.add_parser("validate", help="validate recorded files and list laps per session")
    p.add_argument("data_dir", nargs="?", help="data directory (default: data)")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("monitor", help="show connection and session classification")
    add_common(p)
    p.add_argument("--seconds", type=float, help="stop after this many seconds")
    p.add_argument("--status-every", type=float, default=2.0, help="status line interval (s)")
    p.set_defaults(func=cmd_monitor)

    p = sub.add_parser("sample", help="sample telemetry during Practice/Race and report")
    add_common(p)
    p.add_argument("--seconds", type=float, help="stop after this many seconds")
    p.add_argument("--rate", type=float, help="sampling rate in Hz (default from config)")
    p.add_argument("--groups", help=f"comma-separated channel groups: {','.join(GROUPS)}")
    p.add_argument("--out", help="write samples as JSON Lines to this new file (diagnostics)")
    p.set_defaults(func=cmd_sample)

    p = sub.add_parser("snapshot", help="print key shared-memory values once (no player name)")
    add_common(p)
    p.add_argument("--wait", type=float, default=5.0, help="seconds to wait for the game")
    p.set_defaults(func=cmd_snapshot)

    p = sub.add_parser("channels", help="list telemetry channels")
    p.add_argument("--markdown", action="store_true", help="emit the docs/channels.md table")
    p.set_defaults(func=cmd_channels)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = Config.from_file(args.config) if args.config else Config()
        config = config.with_overrides(log_level=args.log_level)
    except (OSError, ValueError) as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    setup_logging(config, to_file=not args.no_log_file and args.command not in ("channels", "validate"))
    try:
        return args.func(args, config)
    except RuntimeError as exc:  # e.g. not on Windows without --simulate
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
