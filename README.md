# ac-recorder

Records Assetto Corsa laps from shared memory into JSON files (one file per kept lap). It runs as a
small **tray application**: start it, play, and the laps appear in `data\`. The web dashboard lives
in the `ac-dashboard` repo.

The recorder only opens AC's shared memory for reading. It does not touch the game, Content Manager
or their settings, and never reads or stores the player name.

## Use it (Windows 11)

1. Download or build `ACRecorder.exe` (see below) and put it in any folder you like.
2. Double-click it. A status light appears near the clock (click `^` if it is hidden):

   | Icon | Meaning |
   |---|---|
   | grey | waiting for Assetto Corsa, or the game has no Practice/Race session |
   | green | recording |
   | grey ring | paused by you |
   | orange | something went wrong (a lap could not be saved, or the recorder stopped); see the log |

3. Right-click the icon for the menu: two status lines, **Pause / Resume recording**,
   **Open data folder**, **Open log file**, **Quit**.

Laps go to `data\` and the log to `logs\recorder.log`, both **next to the exe**. To change settings
(sample rate, lap rules, folders), copy `ac-recorder.example.json` next to the exe, rename it to
`ac-recorder.json` and edit it; the defaults apply when it is absent. Only one recorder can run at
a time. Quit from the menu to close the current session cleanly.

To publish laps, copy the files you want from `data\` into the `ac-dashboard` repo's `data\` folder
and push (see that repo's README).

## Build the exe

```powershell
. .\scripts\dev.ps1                  # once per terminal: creates .venv, installs, activates
python scripts\build_exe.py          # runs the tests, then writes dist\ACRecorder.exe
```

`--skip-tests` builds only; `--onedir` makes a folder (`dist\ACRecorder\`) that starts faster and is
flagged less by antivirus than the single file. `dist\ac-recorder.example.json` is written next to
the exe. PyInstaller builds for the system it runs on, so build on Windows. The exe is unsigned:
SmartScreen or an antivirus may warn; that is why `--onedir` exists.

## Develop

```powershell
. .\scripts\dev.ps1                  # PowerShell (dot-source it: the leading dot matters)
python -m pytest -q
```

```bash
source scripts/dev.sh                # bash / WSL / Linux: same thing
```

Both scripts create `.venv` if missing, install `requirements-dev.txt` (again only when it changes)
and activate it. If PowerShell blocks the script: `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`.

The recording core uses only the standard library; the tray needs `pystray` and `Pillow`
(`requirements.txt`); `requirements-dev.txt` adds pytest, jsonschema and PyInstaller.

## Command line

The same recorder is available without the tray, mostly for diagnostics:

```powershell
python -m recorder.tray                      # the tray app, from source
python -m recorder.main record               # record to .\data (Ctrl+C to stop), one line per lap
python -m recorder.main validate data        # check files, list laps per session
python -m recorder.main monitor              # connection + Practice/Race classification
python -m recorder.main snapshot             # key values once
python -m recorder.main sample --seconds 60 --out data\diag\run1.jsonl   # 20 Hz diagnostics
python -m recorder.main channels
```

`record` options: `--data-dir`, `--rate`, `--seconds`, `--config file.json`. Every command accepts
`--simulate practice|race|qualify|restart|exit` to run against a fake game on any OS.

## Why was my lap discarded?

`python -m recorder.main validate data` prints each discarded lap with its reason and the numbers
behind it, e.g. `discarded: partial_lap (the recorder's first sample is 45050 ms into the lap ...)`.
The tray menu shows the last lap's outcome, and `logs\recorder.log` has every decision (search for
`session lap`). The reasons are listed in `docs/laps.md`; the ones you will see in normal use:

- `pit_lane`: out-laps, in-laps and stops (any sample in the pit box or pit lane).
- `partial_lap`: the recorder started more than 5 s into that lap.
- `track_limits` / `penalty`: the validity heuristic (more than 2 tyres out, or a penalty).

A lap that starts a second or two before the recorder's first sample (a standing start) is kept.
<<<<<<< HEAD

## Layout

```
recorder/  shm_layout.py ac_shared_memory.py  session_detector.py   channels.py telemetry_sampler.py
           lap_detector.py  json_writer.py recording.py  validate.py  runner.py simulator.py
           service.py (start/pause/status)  tray.py (the tray app)  main.py (command line)
schema/    lap.schema.json  session.schema.json   (canonical; ac-dashboard keeps a copy)
scripts/   dev.ps1  dev.sh  build_exe.py
tests/     unit tests with a fake game, a synthetic lap stream and a fake kernel32
docs/      channels.md (generated)  laps.md (policy, file format, crash safety)
```

## Known limits

- Lap validity is a heuristic (AC has no validity flag); see `docs/laps.md`.
- Race lap 1 from the grid, and the units of steering, tyre wear, damage and G-axes, have not been
  checked against the real game.
- Game exit is detected indirectly (packets stop and the mapping can no longer be re-opened).
- Session restarts are detected by the lap counter dropping.
- The tray and the Windows exe have been exercised with tests and a simulated game only; run it once
  against the real game before relying on it.
=======
>>>>>>> fd135dd273114537727017234066060511e36613
