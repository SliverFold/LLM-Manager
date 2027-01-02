# Phase Q.8 — the uninstall card runs in the Rust shell

Landed in `crates/manager-server/src/installer_jobs.rs` behind
`MANAGER_JOBS_OWNER=shell` — the same switch that already owns install/update,
because uninstall is not a new engine: it shares `JOBS`/`_ACTIVE` with them.
Gate: `tests/test_shell_parity_phase_q8.py`; unit tests in the module (the Q.8
block adds 4, module total 37).

| Route | python | what it does | what it answers |
|---|---|---|---|
| `POST /api/installer/uninstall` | `uninstall` (app.py:19584) | spawns `scripts/uninstall_<kind>.sh` (or `uninstall_media.sh <slug> <dir>`) through the job worker | `{job, log_file}`, or `{message}` 400 |

Windows keeps relaying whole: python routes the family through
`_windows_job_cmd(kind, params, 'uninstall')` first (installer.py 4886-4894) and
that helper is not ported, so the module stays `cfg(unix)`.

## One registry, two clash wordings

`start_uninstall_job` (4857) takes the guard from the same `_ACTIVE` map as
`_start_install_like_job` (3497), so an install in flight blocks the uninstall and
vice versa — and the message is **not** the same:

```
install   '{kind} install already running (job …)'   3503
uninstall '{kind} job already running (job …)'       4874
```

The shared starter therefore carries `busy_word` as a parameter instead of reusing
the operation name. Both directions are pinned in the harness: an
`uninstall-vllm-…` job makes `POST /api/installer/vllm` say `install`, and an
`install-vllm-…` job makes `POST /api/installer/uninstall` say just `job`.

Because the ids carry the operation (`uninstall-<kind>-<ts>`, 4875; log
`uninstall_<kind>_<ts>.log`, 4876), a clash is legible from the id alone — that is
what makes the shared map safe to port second.

## The uninstall table is not the install table

Reusing the Q.4 install table would have been wrong in five places:

* **media slugs share one script** — `uninstall_media.sh <kind> <dir>` (4950-4951);
  there is no `uninstall_invokeai.sh` to exec (4950-4951);
* **intel** runs `uninstall_intel.sh` (4911) while its install runs
  `install_intel_venv.sh`;
* **qwen** keeps the suffix: `uninstall_qwen_tools.sh` (4929) — its venv default
  `~/vllm-venv` matches the install card, the script name does not;
* **comfyui** takes a fourth argument, `remove_checkout` (4902-4903), where its
  install takes three;
* **searxng** has an uninstall arm (4948) that the route's allow-list never
  reaches — ported anyway, because the table is the table.

`remove_venv`/`remove_checkout`/`remove_workspace` go through python truthiness,
not JSON truthiness: the **string** `"0"` becomes `true` and `""` becomes `false`
(4896, 4902, 4914). `profile` is `(params.get('profile') or '').strip()` (4913, 4917) — `null` gives `''`,
never `'None'`, and a padded name is trimmed before the script sees it.

## The allow-list is not the message either

The route accepts `llamafactory` and every `MEDIA_BACKENDS` slug (app.py 19593),
while its 400 string stops at `unsloth`. A shell that built its allow-list from the
error message would refuse media uninstalls outright, so the parametrized harness
test posts all 20 accepted kinds and requires a 200 + the `uninstall-<kind>-<ts>`
id, and one test pins the 400 text verbatim.

## Two clocks, one timestamp

python reads `int(time.time())` **twice** (4875 for the id, 4876 for the log
name), so a request landing on a second boundary gets an id and a log file with
different stamps. The shell takes one `ts` for both. That is the one place the
shell is deliberately not bug-for-bug: the pair is always read back together by
`GET /api/installer/logs?job=`, and a mismatch is not observable except as a
missing log.

## Cross-test race this phase exposed

`the_install_cards_clash_before_they_look_at_the_body` plants `running` jobs for
`paiton`/`radiance`/`strata` in the process-global registry to prove the guard runs
before the body is read. `cargo test` runs tests on parallel threads, so
`paiton_install_and_strata_tag_fail_where_python_hits_join` — which starts a real
`paiton` job — intermittently got the planted clash instead of starting (seen as
`paiton install already running (job paiton-1)`). Tests that plant an `_ACTIVE`
entry or start a real job in that key space now hold one `ACTIVE_GUARD_LOCK`;
37/37 three runs in a row.
