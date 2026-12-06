# Lap detection and storage (R-03, R-04, R-05)

## How a lap is delimited

The game decides. A lap ends when the game's completed-laps counter increments, and its time is the
game's last-lap time (which may update a few samples later; the recorder waits up to
`lap_time_wait_ticks` (3) for it). `elapsed_ms` in a lap file is the game's own lap timer.

Two quirks of the real game are handled by trimming, not by discarding: the game resets its lap
timer about one sample **before** it increments the counter (the last sample can read 0 ms), and the
timer can still be high for a sample after a lap starts. Samples whose timer is out of step with the
lap (more than 1 s below the lap's peak at the end, or a drop at the start) are cut off.

A lap whose first sample is a second or two in (standing start, recorder started just before the
line) is **kept**; `lap.quality.start_offset_ms` says how late. Only a lap first seen more than
`max_start_offset_ms` (5000) in is a `partial_lap`.

## Retention policy

Every lap that ends gets a decision. Kept laps are written; discarded laps are listed in
`session.json` with their reason (and logged). The first matching reason wins.

| Reason | Meaning | Default |
|---|---|---|
| `pit_lane` | in the pit box or pit lane at any sample (out-laps, in-laps, stops) | always |
| `missing_signals` | the lap counter or lap timer was `null` on some sample | always |
| `too_short` | fewer than 2 samples, or lap time below the minimum | `min_lap_time_ms` (10 000) |
| `no_lap_time` | the game reported no lap time | always |
| `partial_lap` | the recorder joined mid-lap | first sample > `max_start_offset_ms` (5000) in |
| `lap_time_mismatch` | the samples do not reach the game's lap time (stale or wrong time) | within 1 s |
| `track_limits` | more than `max_tyres_out` tyres outside the limits at some sample | 2 (3 or 4 out = discard) |
| `penalty` | penalty time was added during the lap | any |
| `session_restart`, `session_ended`, `game_disconnected` | the lap was interrupted | always |
| `counter_reset`, `counter_jump` | the lap counter went backwards or skipped | always |

There are deliberately no checks on telemetry gaps, speed or spline position: the lap time comes
from the game, so a short hole in the samples does not make it wrong. `lap.quality` records
`start_offset_ms` and `max_sample_gap_ms` (longest step of the lap timer between samples) as
evidence only. Every discard stores a `detail` string with the numbers, in `session.json`, in
`recorder validate` and in `logs/recorder.log`.

All thresholds live in `Config` and can be overridden in a JSON file passed with `--config`; the
values used are stored in every `session.json` (`recorder.lap_policy`).

### Validity is a heuristic

AC's shared memory has **no lap-validity flag**. `track_limits` and `penalty` are a conservative
guess, not the game's verdict. Every kept lap stores the evidence under `lap.validity`:
`max_tyres_out`, `penalty_added_s`, and `game_best_improved` (whether the game's best time improved
on that lap; an invalid lap normally does not improve it, but neither does a slower valid lap, so
it is evidence only). `game_flag` is always `null`. `session.json` records the game's
`penalties_enabled` setting. Compare these with the game during the live checklist and tune
`max_tyres_out` if needed.

## Files

```
data/<practice|race>/YYYY-MM-DD/<track[__layout]>/session_<session_id>/
    session.json      created at session start, updated after every lap, closed at the end
    lap_001.json ...  one file per KEPT lap, numbered in the order saved
```

- The date folder is this computer's local date at session start; timestamps inside files are UTC.
- `lap_NNN` is a sequence number, **not** the game's lap number (discarded laps leave gaps in the
  game's numbering; a session restart starts a new `run`). The game's number is `lap.number`; the
  unique id is `lap.lap_id` = `<session_id>-r<run>-l<number>`.
- A session restart keeps the `session_id`; laps after it have `run` 2, 3, ...

### Lap file

`schema/lap.schema.json` is canonical. Column-oriented: `columns` names the entries of each row in
`samples`. `columns[0]` is `elapsed_ms` (game lap timer), `columns[1]` is `distance_m` (distance
along the lap from the start line, from spline position and track length); the rest are the
channels in `docs/channels.md` (minus those folded into the lap block). A 100 s lap with all 58
channels at 20 Hz is about 0.6 MB (an object per sample would be about 2.4 MB).
`lap.sector_times_ms` is as reported by the game: whether the game reports per-sector or cumulative
times is unverified (`recorder validate` reports which it looks like); a final sector that could
not be read reliably is `null`.

### session.json

`schema/session.schema.json`. `status` is `recording` until the session ends, then `complete` with
an `end_reason` (`status_off`/`session_ended`, `game_disconnected`, `recorder_stopped`). A session
still `recording` after the game closed means the recorder was killed. A session in which nothing
happened (no laps, no discards, no restarts) leaves no folder. It also lists every kept lap
(`laps`) and every discarded lap with its reason (`discarded`), which is what to compare with the
game's lap list.

## Crash safety

Each file is written to a hidden temporary file in the same folder, fsynced, then moved into place
atomically. Lap files are created without overwriting (the next free number is used). `session.json`
is the one file replaced atomically. Leftover `.*.tmp` files are removed when `record` starts. A kill
at any moment therefore loses at most the lap in progress; completed laps are on disk the moment
they finish.

The in-progress lap is not checkpointed to disk: an unfinished lap is discarded by policy anyway,
so a checkpoint would never be kept. If partial laps are ever wanted, add it then.
