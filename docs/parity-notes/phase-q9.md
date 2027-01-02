# Phase Q.9 — the Paiton and Radiance Uninstall buttons (2027-01-02)

Two ledger rows flipped: **138 routes · 116 SHELL / 22 RELAY** (20 real left, 2
by-design loopback callbacks). Both routes answer in `media_docker.rs` under
**`MANAGER_MEDIA_OWNER`**, not `MANAGER_JOBS_OWNER`:

| route | python | shell handler |
|---|---|---|
| `POST /api/installer/paiton/uninstall` | app.py 19269 → `installer.uninstall_paiton` 981 | `handle_paiton_uninstall` |
| `POST /api/installer/radiance/uninstall` | app.py 19140 → `installer.uninstall_radiance` 4809 | `handle_radiance_uninstall` |

The flag choice is the whole point of the phase: `/api/installer/uninstall`
(Q.8) queues a **job** in `JOBS`/`_ACTIVE` and tails a log, so it belongs to the
jobs switch. These two are synchronous teardowns of *containers* — the same CLI
surface as `/api/installer/paiton/stop|restart|update` (Q.1) — and create no job
at all. Same flag as their Start/Stop siblings means one switch decides who owns
the Paiton card end to end, which is what the two-ledgers rule protects.

## Facts pinned

* **`docker not found` only guards Paiton.** `uninstall_paiton` opens with
  `shutil.which('docker')`; `uninstall_radiance` has no such check, so on a box
  without docker its sweep yields `nothing to remove` **and success=true**, with
  the weights note still appended. Not a bug to fix — a shape to mirror.
* **Paiton deletes images BY ID.** `docker images ghcr.io/eliovp/paiton-vllm-plugin -q`
  lists every tag *and* digest copy; `rmi` per id, counted only when rc==0, and
  the message prints `img_id[:12]`. Containers go first because a leftover
  container pins the image and `rmi` then fails silently.
* **Radiance matches images on REPO, not tag**: `docker images --format
  {{.Repository}} {{.ID}}`, keep rows whose repo starts with `stilldeadcode/`
  AND contains `radiance` — that catches the legacy `stilldeadcode/vllm-radiance`
  and digest copies, and rejects `ghcr.io/stilldeadcode/radiance` (prefix, not
  substring). Split on the FIRST space; a line that doesn't split in two is skipped.
* **Volumes are counted regardless of rc** in the radiance sweep (`vols += 1`
  after the rm, no check), while paiton appends `volume <name>` the same way.
* **Repo removal needs the marker dir**: `repo.is_dir() and (repo/'paiton_vllm_plugin').is_dir()`
  — a stray `~/paiton-vllm-plugin` folder is never deleted. `repo` comes from
  `platform.json['paiton_repo']` (expanduser), read per call.
* **`remove_repo` goes through python truthiness**: absent → True; `0`, `null`,
  `''` → False; the string `"0"` → **True** (a form that posts "0" removes the
  clone). `py_truth` is the helper.
* **The EACCES branch keeps the partial list**: root-owned files in the mounted
  cache dirs make `rmtree` fail partway, so the answer is
  `removed <detail>\u2014 repo files are root-owned (Docker wrote them); finish with:
  sudo rm -rf '<repo>'` with `success:false`, `detail` = what went (or `nothing`),
  and — because python `return`s inside the except — **the `~/.cache/paiton-*`
  sweep never runs**. A non-permission OSError instead prints
  `— repo removal failed: <e>`; python's `str(OSError)` and Rust's `io::Error`
  Display differ there, so only the PermissionDenied wording is pinned.
* **Both write `~/logs/uninstall_<kind>_<ts>.log` whatever the outcome** —
  including `docker not found`. That name is what `installer_logs.rs`'s paiton /
  radiance patterns match, so the card's "last run" line flips to
  `action: "uninstall"`; the harness asserts the timestamp matches the file.
* **Both clear the installer status cache** (`inst_status::clear_status_cache`)
  so the installed badges drop without a reload — app.py 19147/19275.

## Deliberate divergence

A shell-answered uninstall can only clear the **shell's** status cache. The
Python backend still running on :9000 keeps its own `_INSTALLER_STATUS_CACHE`,
and nothing crosses processes to bust it, so a card polled through the backend can
show a stale installed badge for up to the 30 s TTL after an uninstall. It
self-heals on the TTL; the persisted snapshot file is untouched, exactly like
python's `dict.clear()`.

## Tests

* `crates/manager-server/src/media_docker.rs` — 6 new unit tests (message shapes
  incl. the em-dash weights note on the empty case, the repo-not-tag filter
  table, docker-absent / empty / counted bodies, the sudo-hint body, and the log
  file name). Module total 20 passed.
* `tests/test_shell_parity_phase_q9.py` — the contract over a **PATH stub
  docker** whose answers come from `$Q9_DOCKER_DIR` files and whose argv lands in
  `$Q9_ARGV`: full paiton sweep (argv order + repo/cache dirs gone, decoy kept),
  `remove_repo:false` keeps the clone, `"0"` removes it, docker-absent failure +
  its log, a **real** root-owned repo that forces the partial/sudo-hint answer,
  radiance by-repo matching with one `rmi` failing, weights kept with the note,
  the last-logs coupling, and flag-off relay byte-for-byte for both routes.
* Windows gate: `cargo +1.101.0 check -p manager -p manager-server --target
  x86_64-pc-windows-gnu` — 0 warnings. (It also caught a duplicated `searxng`
  match arm left in Q.8's uninstall table; python has one arm, now so does Rust.)
