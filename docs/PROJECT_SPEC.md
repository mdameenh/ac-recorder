# Assetto Corsa Personal Analytics

**Version:** 0.9 | **Status:** Requirements baseline | **Updated:** 2026-12-06

## 1. Purpose

Record my own Assetto Corsa laps (Practice and Race) as individual JSON files, then publish them to a static dashboard for historical analysis. Priority: reliable lap recording, not live display.

## 2. Repositories

Two independent repos, linked only by the versioned lap JSON schema.

| Repo | Contents | Runs on | Deploy |
|---|---|---|---|
| `ac-recorder` | Telemetry recorder, local JSON storage, tray/status UI, schema + examples | Windows 11, beside the game | Local install |
| `ac-dashboard` | Static web app + lap JSON data | GitHub Pages | GitHub Actions on push |

Local layout:

```text
D:\Workspace\AC_Analytics\
  ac-recorder\   recorder\, data\, tests\, docs\, schema\lap.schema.json, README.md
  ac-dashboard\  site\, data\{practice,race}\..., scripts\, tests\, .github\workflows\, README.md
```

**Publishing = git push.** Copy lap files from the recorder's `data\` into `ac-dashboard\data\` (same folder structure), commit and push. GitHub Actions validates the files, builds an index, and republishes the site. No backend, API or login service.

**Schema contract**
- `ac-recorder/schema/lap.schema.json` is canonical.
- `ac-dashboard` keeps a copy; CI rejects unsupported `schema_version` values.
- Schema changes bump the version.

## 3. Environment and constraints

- Windows 11, original Assetto Corsa, launched via Content Manager, with Custom Shaders Patch.
- Main car: RSS Formula Hybrid 2026.
- Python recorder (standalone, lightweight tray/status UI; technology open).
- Do not modify the AC or Content Manager installation or configuration.
- Incremental development; verify every milestone.

## 4. Architecture

```text
AC (Content Manager) -> Recorder -> local lap JSON (practice/ | race/)
                                          | copy + git push
                                          v
              ac-dashboard repo -> GitHub Actions (validate + index) -> GitHub Pages
```

- The recorder reads AC shared memory after API and struct versions are verified.
- Recorder components stay separate: shared-memory access, session detection, lap detection, sampling, persistence, UI.
- The static site loads an `index.json` generated at build time, then fetches individual lap files on demand.

## 5. Recorder requirements (`ac-recorder`)

**R-01 Connection and classification**
- Detect shared-memory availability, connection and disconnection.
- Read session type, track, layout, car and session state.
- Classify automatically as `practice` or `race`; other modes are not recorded.
- Log the raw session-type value.

**R-02 Telemetry** (20 Hz default, configurable)
- Candidate channels: timestamp, speed, RPM, gear, throttle, brake, steering, position/velocity, G-force, wheel speed, suspension, wheel load, tyre temperature/pressure/wear, lap counter, lap times, spline position, validity, fuel, damage.
- Verify each channel's availability, units and update rate in the live game before guaranteeing it.
- Use `null` for unavailable values, never `0`. Document units.
- Measure CPU and data volume at 20 Hz.
- RSS Formula Hybrid 2026-specific channels come later.

**R-03 Lap detection and retention**
- Detect lap start and completion; assign samples to the correct lap.
- Save each completed, valid lap exactly once.
- Discard invalid laps, out-laps and incomplete laps.
- Capture lap and sector times when available.
- Handle pit transitions, restarts, counter resets and game shutdown.
- If no reliable validity signal exists, define a safe policy; never assume valid.

**R-04 Storage**
- Layout: `<practice|race>/YYYY-MM-DD/<track_layout>/session_<id>/{session.json, lap_NNN.json}`.
- Session metadata once per session; one file per retained lap.
- `lap_NNN` is the order saved (not the game's lap number, which is `lap.number`); a session restart starts a new `run` in the same session folder.
- Race uses the same driver-only channels as Practice; no opponent or strategy data.

**R-05 Integrity**
- Temporary file, then atomic move; lap files are never overwritten; stale temp files are swept at start.
- No checkpoint of the in-progress lap: unfinished laps are discarded by policy, so it would never be kept. Completed laps are on disk the moment they finish. (Add it if partial laps are ever wanted.)
- Every lap file has a schema version and unique `session_id` and `lap_id` (`<session_id>-r<run>-l<number>`); the dashboard detects duplicates by `lap_id`.
- Log errors and state transitions.

## 6. Dashboard requirements (`ac-dashboard`)

**D-01 Build and validation (CI)**
- On push, validate every lap file against the schema: version, required fields, types, file size and sample count.
- Fail the build with a clear per-file error on malformed or unsupported files.
- Detect duplicate session and lap IDs.
- Generate `index.json` (sessions and lap summaries) and publish to GitHub Pages.

**D-02 Analysis UI**
- Sections: Practice and Race.
- Browse sessions and laps; filter by date, track, layout and car.
- Show best lap and lap-time progression.
- Compare two laps; plot speed, throttle, brake, gear and other channels against distance.
- Show only metrics present in the data; missing optional channels must not break the UI.

## 7. Lap file schema (v1, implemented; details in `ac-recorder/docs/laps.md`)

Canonical: `ac-recorder/schema/lap.schema.json` and `session.schema.json`. Rows are column-oriented (`columns` names each entry of a row), about 4x smaller than one object per sample (0.6 MB vs 2.4 MB for a 100 s lap with 58 channels).

```json
{
  "schema_version": 1,
  "session": {"session_id": "", "type": "practice", "track": "", "layout": null, "car": "", "started_at": "ISO-8601 UTC"},
  "lap": {"lap_id": "", "number": 3, "run": 1, "lap_time_ms": 128450, "sector_times_ms": [41000, 44000, 43450],
          "sample_count": 2570, "completed_at": "ISO-8601 UTC",
          "validity": {"game_flag": null, "policy": "heuristic_v1", "max_tyres_out": 0, "penalty_added_s": 0.0, "game_best_improved": true}},
  "columns": ["elapsed_ms", "distance_m", "speed_kmh", "rpm", "..."],
  "samples": [[0, 0.0, 120.5, 8500, "..."], [50, 1.7, 122.1, 8620, "..."]]
}
```

Rules:
- `elapsed_ms` is the game's lap timer; `distance_m` is distance along the lap.
- Units are in column names or `session.json` `units`; `null` for unavailable values.
- Identical structure for Practice and Race; no absolute paths; no player name.
- Lap validity is a heuristic (AC has no validity flag); evidence is stored per lap.

## 8. Non-functional requirements

- **Reliability:** survives session changes and unexpected game exit.
- **Low overhead:** no noticeable game impact.
- **Integrity:** no partial files.
- **Testability:** core logic testable with mocked or recorded samples.
- **Traceability:** logs explain missed laps, unsupported channels and connection failures.
- **Privacy:** data stays local until I push it. **GitHub Pages sites are publicly reachable even when the repo is private** (except on Enterprise plans), so published laps are public unless the hosting choice changes (see section 11).
- **Size:** keep the repo well under GitHub's recommended limits (about 1 GB); monitor data growth per lap.

## 9. Milestones

Do not proceed until a milestone's acceptance criteria are demonstrated.

**Recorder (`ac-recorder`)**

| ID | Scope | Acceptance |
|---|---|---|
| R0 | Setup: Python, venv, repo; inspect shared-memory API | Environment reproducible; fields mapped to source spec; AC and Content Manager untouched |
| R1 | Diagnostic reader | Connects, reports sensible metadata, live values update, survives game exit and restart; units documented |
| R2 | Session classification | Practice and Race classified correctly; other modes not recorded; restarts detected |
| R3 | Lap detection | Each retained lap detected exactly once; samples correctly assigned; invalid laps, out-laps and pit transitions handled |
| R4 | JSON persistence | One parseable, schema-valid file per lap; atomic writes; no overwrites; crash-safe |
| R5 | Real-session validation | Real Practice and Race sessions match the game's lap count and times; directories correct; same schema |

**Dashboard (`ac-dashboard`)**

| ID | Scope | Acceptance |
|---|---|---|
| D1 | Static site with local index build: tables, filters, trends, lap comparison | Works from local `data\` files; plots use real data; missing channels tolerated |
| D2 | GitHub Actions: validate, index, deploy to Pages | Push of valid files publishes automatically; malformed or duplicate files fail the build with clear errors |

## 10. Workflow per milestone

1. Agree on scope.
2. Inspect the API or data format first.
3. Implement only that milestone.
4. Run a focused test, plus a live AC test where needed.
5. Compare output with the game.
6. Record results and decisions here.
