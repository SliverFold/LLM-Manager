# Phase Q.14 — Update All under MANAGER_UPDATE_ALL_OWNER

Four routes, app.py:19012-19048 (all `@require_local` → the REMOTE 403 gate stays
in the shell): `POST /api/installer/update-all` (`update_all_start`),
`POST /api/installer/update-all/scan` (`update_all_scan_start`),
`GET /api/installer/update-all` (`update_all_status` — the snapshot; there is no
`/status` sub-path), `POST /api/installer/update-all/cancel`
(`update_all_cancel`). The write-route ledger tracks the three POSTs (line
93-95, RELAY); the GET is a read and lives outside that ledger. Flipping Q.14
moves 3 rows: 120 SHELL / 20 RELAY → 123 / 17. Job records and log tails are read
from the snapshot, not separate routes. Logic lives in `installer.py`
(`update_all_status/trigger/scan/cancel` + `_update_all_sweep` +
`_run_tool_update`); app.py only wraps it.

## Q.14a — shared core (this commit)

Nothing registered: live traffic unchanged, all five still relay.

What is now in `update_all.rs` (cfg(unix), mirroring `installer_jobs`):

- **catalog** — `config/update_all.json` (0600 via the shared atomic writer,
  python key order, `saved_at` last), `load_update_all_catalog` restoring the
  headline but never a running sweep (interrupted sweep → `interrupted`, running
  jobs → `interrupted`, before entries keep state), `save` +
  `record_outcome(kind, name, status, detail)` for the on-card verdicts,
  `scan_skipped_tools` (the two media slugs a CLI probe also owns), `due` =
  `UA_SCAN_TTL_SECS` age of `scanned_at` (6 h).
- **the verdict model** — key `kind|name`; `verdict_ts` only when a sweep outcome
  lands (`record_outcome`); a verdict is stale when `at_version` != the detected
  version, and `_entry_at_version` says a missing/empty `at_version` matches only
  "no version". A failed probe keeps `installed` + `version` and sets
  `probe_failed` (never uninstalls a tool over a hung `--version`).
- **concurrency** — `UA_LOCK`/`UA_SWEEP_LOCK`/`UA_STATE`; `UA_INSTALL_SEMAPHORE`
  as a real counting semaphore (`UA_MAX_CONCURRENT` = 4, Condvar scheduler,
  python `Semaphore._release` order: notify one before the waiters list is
  touched); `lane_for` kind round-robin (an unlisted kind gets its own lane —
  python `setdefault`); `ua_interleave` round-robin across lanes in sorted-lane
  order (python's sort is stable so the buckets stay in first-seen order — a
  comparison sort would reorder them); `UA_MAX_FAILURES` = 5,
  `ua_check_aborted` raising "update run aborted after N failed targets".
- **time** — `iso_now` reused from `installer_jobs` (python `isoformat()`: the
  6-digit fraction appears only when there is a microsecond), `parse_iso`
  (days_from_civil) and `wall_secs` on LOCAL fields — python compares local with
  local, so against the system epoch an MST box reads 7 h stale and rescans on
  every GET.

Generator: `tools/gen_update_all_tables.py` parses `installer.py` by ast (never
imports it — it execs at scale) and emits `update_all_gen.rs`: `UA_TOOLS` (19
cli + 11 media, with `kind_for_display`) and `UA_DETECTIONS` (check/update/
needs_scan/pinned/note per kind). Same parse the parity tests use, so tables and
checks can't drift.

## Bug found in the Python, fixed in both trees

`_update_all_sweep`'s merge bound `version` only in the detection-success branch.
The staleness check below reads `version`, so a **failed probe** compared
against the *previous* tool's version (verdict stuck for the wrong reason) — and
if the first row's probe failed, `NameError` escaped the `finally`, so the scan
never saved tools, never wrote `scanned_at`, and the card kept stale rows.
`version = old.get('version') or ''` now binds in the failed-probe branch in
`~/LLM-Manager/installer.py` and the vendored copy here; the Rust mirrors it.
`update_all::tests::a_failed_probe_never_uninstalls_a_tool` pins the Rust side;
the py twin goes in with Q.14b's verification pass.

## Left in Q.14

- **b**: `scan_worker` (bounded pool 8, catch_unwind per detector, merge_row
  verdict carry) + `GET /api/update-all` (snapshot + `update_all_needs_scan` +
  detached scan) and `POST /api/update-all/scan`; live-vs-py catalog cmp.
- **c**: `sweep_worker` (`_run_tool_update` per job: lane walk, semaphore, job
  records, stdout tail classifier, 3600 s cap, SIGTERM-then-SIGKILL, log ring) +
  the trigger/status/jobs/log routes; then the 5 ledger rows flip (138 routes:
  99 SHELL → 104 SHELL, 39 RELAY → 34).
