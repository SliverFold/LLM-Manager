# Phase Q.6 — the three install cards' own jobs (`paiton` / `radiance` / `strata`)

Landed in `crates/manager-server/src/installer_jobs.rs` behind
`MANAGER_JOBS_OWNER=shell`, like every other job family. Gate:
`tests/test_shell_parity_phase_q6.py`.

| Route | python | id / log stem | argv |
|---|---|---|---|
| `POST /api/installer/paiton` | `start_paiton_job` | `paiton-<ts>` / `paiton_<ts>.log` | `install_paiton.sh <model or 'qwen38'> <port or ''> [--kv-cache x] [--context y]` |
| `POST /api/installer/radiance` | `start_radiance_job` | `radiance-<ts>` / `radiance_<ts>.log` | `install_radiance.sh` (body ignored) |
| `POST /api/installer/strata` | `start_strata_job` | `strata-<ts>` / `strata_<ts>.log` | `install_strata.sh <tag or image_tag() or ''>` |

Every refusal is a 409 with `"<kind> install already running (job <id>)"` for the
clash; `_ACTIVE` is checked before the body is read, so a live job answers even
for a body that would have been refused.

## Slot names are the whole story

Install uses `_ACTIVE['paiton' | 'radiance' | 'strata']`; the Q.5 downloads use
`paiton_download` / `radiance_download` / `strata_download`. Separate slots, so an
install and a download of the same product run side by side — and sharing one key
would have silently blocked the card.

## str() versus Popen

Paiton's `port` and `context` are built with `str(x or '')`, so any JSON value
arrives as text. `str()` of a container is python's **repr**, not JSON
(`{'a': 1}`, `[1, 'y']`), which is why the container branch calls
`auth_write::py_repr` rather than the JSON writer; scalars keep `py_text`.
`model` and `kv_cache` are passed to `Popen` unwrapped, so a non-string is a
`TypeError` — but only after the job is registered: the API still answers 200 with
a job id, and the job lands in `failed` with
`expected str, bytes or os.PathLike object, not <type>` in its `detail`. Argv
order decides which field raises first (`model` before `kv_cache`). Strata's
`tag` is raw the same way; radiance has no body field at all.

## The bug this phase caught

`installer_jobs::scripts_dir()` used `regen::scripts_dir()` —
config/platform.json's `generated_scripts_dir` = `<repo>/scripts/generated` — for
**every** installer script. python uses `SCRIPTS_DIR = Path(__file__).parent /
'scripts'`; `scripts/generated/` holds only the `mgr_*_start/stop.sh` service
pairs regen.rs writes. With the flag on, every P.3 / P.4 / Q.5 job would have
exec'd a file that does not exist.

The harness never saw it because its `Shell` fixture created the stubs under
`scripts/generated/` and every expectation was built from that same attribute, so
both sides were wrong together. Fixed by:

* `installer_jobs::scripts_dir()` → `<repo_dir>/scripts` (`config_read::paths().repo_dir`,
  the same root python anchors `SCRIPTS_DIR` on), and
* `test_shell_parity_phase_p3.py` + `test_shell_parity_phase_q4.py`'s shared
  `Shell` fixture → stubs in `<repo>/scripts`;
* `test_shell_parity_phase_q6.py` asserts the script path itself
  (`"$ bash <repo>/scripts/install_radiance.sh"`) and that
  `/scripts/generated/` never appears in the recorded command line.

## Correction after the first green run: python fails in `join`, not in `Popen`

The first version of this phase mirrored python's failure as if `Popen(cmd)`
raised it:

    expected str, bytes or os.PathLike object, not dict

That message does exist in `_job_worker`, but it sits inside
`with Popen(...) as p:` **after** the call, on `os.path.basename(cmd[0])`, so it
only fires when Popen itself succeeds. The real first failure is one line
earlier:

    f.write("\n$ " + " ".join(cmd) + "\n")

so a non-string body value (`model`, `kv_cache`, strata's `tag`) dies in
`str.join`:

    sequence item <N>: expected str instance, <type> found

with `<N>` the item's index in the **whole** argv (`[bash, script, model, port]`
→ model=2; `… --kv-cache x` → kv_cache=5), resolved left-to-right, so a bad
`model` hides a bad `kv_cache` behind it. The job has already been registered by
then, so the route still answers 200 with an id, the entry ends `failed` with
that text, and the log holds the `=== install started … ===` header and nothing
else — the `'$ …'` line is what raised. CPython 3.14 confirms the text and the
indices; the shell now builds argv as `Vec<Arg>` (`Arg::S` / `Arg::Bad(type)`)
and `arg_strings` produces the message, so the position arithmetic is in one
place. Because python stores `params.get('model')` in the entry whatever it is,
`Job.model` became a JSON `Value` — `{"model": {"a": 1}}` comes back from
`GET /api/installer/jobs` as that object.

## Second bug: two requests in the same second share one job id

Ids are `<stem>-<int(time.time())>`, so a double click registers the **same** id
twice — and the same log file. python's `JOBS` is a dict: `JOBS[job_id] = {…}`
replaces the entry where it sits. The Rust ledger is a `Vec` and every
registration *pushed*, so a collision left two entries under one id and
`finish_failed` / the worker's status write then mutated the **first** one while
the caller watched the second stay `running` forever (probe: three POSTs, two
`paiton-1798873042`, one `running` job that never ended). Every registration now
goes through `put_job`, which replaces by id (and keeps the original position,
like dict insertion order).
