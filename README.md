# ac-recorder

Records Assetto Corsa laps from shared memory into JSON files. This is the recorder repo; the web
dashboard lives in `ac-dashboard`. See `PROJECT_SPEC.md`.

**Status:** R-01/R-02 (connection, classification, telemetry) verified against the real game for
static metadata and struct layout. R-03 (lap detection), R-04 (JSON files) and R-05 (validation
tool) are implemented and unit-tested against a simulated game, **but not yet run against real
laps**; the checklist below is how that gets proven. The tray UI is not built yet.

## Setup (Windows 11)

```powershell
cd D:\Workspace\AC_Analytics\ac-recorder
.venv\Scripts\activate
pip install -r requirements-dev.txt     # pytest + jsonschema (the recorder itself has no dependencies)
python -m pytest -q
```

The recorder only opens AC's shared memory for reading. It does not touch the game, Content Manager
or their settings, and never reads or stores the player name.

## Commands

```powershell
python -m recorder.main record               # record laps to .\data  (Ctrl+C to stop)
python -m recorder.main validate data        # check files, list laps per session
python -m recorder.main monitor              # connection + Practice/Race classification
python -m recorder.main snapshot             # key values once
python -m recorder.main sample --seconds 60 --out data\diag\run1.jsonl   # 20 Hz diagnostics
python -m recorder.main channels
```

`record` prints one line per lap as it ends (`saved ...` or `discarded: <reason>`). Options:
`--data-dir`, `--rate`, `--seconds`, `--config file.json` (policy thresholds, see `docs/laps.md`).
Every command accepts `--simulate practice|race|qualify|restart|exit` to run against a fake game
on any OS (`record` also takes `--sim-lap-time`, `--sim-start-offset` = connect that many seconds late, `--sim-cut-laps`).

## Live checklist for R3, R4, R5 (needs the real game)

Do Practice first, then Race.

1. `pip install -r requirements-dev.txt`, then `python -m recorder.main record --data-dir data`.
2. **Practice, about 10 minutes**, leaving the pits as normal: the out-lap, then 4 or 5 clean laps,
   then deliberately: one lap with a heavy cut (all four wheels off the track), one lap that ends in
   the pit lane, and one **session restart** mid-lap. Note the game's own lap times as you go.
3. Ctrl+C, then `python -m recorder.main validate data`.
4. Compare the printed table with the game's lap list:
   - every clean lap present, lap times equal to the millisecond;
   - out-lap, in-lap and the restart lap discarded; the first full lap kept even though it starts
     behind the line;
   - the cut lap discarded (or not: tell me what the game said about it, and see
     `lap.validity` in its file / `penalties_enabled` in `session.json`);
   - `0 error(s)`, and the `sector times:` line says per-sector or cumulative, not `neither`.
5. **Race**: a short race with a standing start. Check the same things, and in particular whether
   **lap 1 from the grid** is kept or discarded and whether the game counts it as a lap.
6. Check `data\` has `practice\` and `race\` folders, and that a lap file is about 0.6 MB per 100 s.
7. Send me: the `validate` output for both sessions, the game's lap times, and anything that
   surprised you. Rules and thresholds are tuned from that.

## Why was my lap discarded?

`python -m recorder.main validate data` prints each discarded lap with its reason and the numbers
behind it, e.g. `discarded: partial_lap (the recorder's first sample is 45050 ms into the lap ...)`.
The same lines are in `logs\recorder.log` (search for `session lap`). The reasons are listed in
`docs/laps.md`; the ones you will see in normal use:

- `pit_lane`: out-laps, in-laps and stops (any sample in the pit box or pit lane).
- `partial_lap`: you started `record` more than 5 s into that lap.
- `track_limits` / `penalty`: the validity heuristic (see `docs/laps.md`).

A lap that starts a second or two before the recorder's first sample (a standing start) is kept.

## Layout

```
recorder/  shm_layout.py ac_shared_memory.py  session_detector.py (R-01)  channels.py telemetry_sampler.py (R-02)
           lap_detector.py (R-03)  json_writer.py recording.py (R-04)  validate.py (R-05)
           runner.py simulator.py main.py
schema/    lap.schema.json  session.schema.json   (canonical; ac-dashboard keeps a copy)
tests/     186 tests with a fake game, a synthetic lap stream and a fake kernel32
docs/      channels.md (generated)  laps.md (policy, file format, crash safety)
```

## Known limits

- Lap validity is a heuristic (AC has no validity flag); see `docs/laps.md`.
- Unverified until the live check: race lap 1 from the grid, the steering,
  tyre-wear, damage and G-axis units, and `distance_traveled_m` (it read 17 km at lap 0, so it looks
  cumulative; it is not used for anything).
- Game exit is detected indirectly (packets stop and the mapping can no longer be re-opened).
- Session restarts are detected by the lap counter dropping.
