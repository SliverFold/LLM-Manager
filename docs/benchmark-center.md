# Benchmark & Auto-Tuning Center

The **Benchmark Center** button in the dashboard header opens a centre for measuring,
tuning and comparing the inference engines this manager runs, and for applying a
recommended configuration. Everything is measured on this machine. Nothing is copied
from other installations: no configs, paths, ports, model lists or engine versions.

## Architecture

```
frontend/components/dashboard/benchmark-center.tsx   UI (10 tabs + apply dialog)
        │  /api/benchcenter/*  (Next.js proxy → Flask :9000)
benchcenter/api.py        Flask blueprint, targets, one run at a time, engine control
        │  installer job queue → scripts/benchcenter_run.py
benchcenter/runner.py     the job: suites per configuration, progress/log/cancel files
  ├─ suites.py            perf (prefill/decode split), long context, cache, concurrency,
  │                       quality, stability
  ├─ client.py            OpenAI-compatible streaming client (engine timings when given)
  ├─ workloads.py         real populated prompts (code/docs/prose), needles, sentinels
  ├─ quality.py           versioned fixtures + deterministic validators
  ├─ sandbox.py           generated code: AST whitelist + isolated subprocess, timeout
  ├─ telemetry.py         RAM / VRAM / swap / GPU temp + power sampling, safety limits
  ├─ tuning.py            staged search plan (phases A–H)
  └─ recommend.py         constraints, normalized scores, profiles, Pareto front
benchcenter/adapters.py   per-backend parameters (Basalt, llama.cpp; passive for others)
benchcenter/apply.py      preview / apply / restore, locks, apply history
benchcenter/store.py      run storage + read-only listing of older benchmark archives
benchcenter/schema.py     run record v1, failure classes, secret sanitizing, migration
```

The package does not depend on Flask; only `api.py` does. The engine is started and
stopped through the manager's existing endpoints (`/api/service/<key>/start|stop`,
`/api/media/backend/start|stop`). The runner asks the manager to apply each candidate
through `/api/benchcenter/internal/apply`, which requires a per-run token.

## Targets and backends

| Backend | Adapter | Tunable |
|---|---|---|
| llama.cpp services | `LlamaCppAdapter` | context size, KV cache type, the manager's performance presets — only flags confirmed by the installed `llama-server --help` |
| Basalt models | `BasaltAdapter` | options confirmed by the installed Basalt `--help` |
| other OpenAI-compatible services | `PassiveAdapter` | none (benchmark only) |

The adapter reads `--help` once and caches it. A parameter is offered for tuning only
when the flag appears there (`verified`). A parameter the manager already uses but the
help text does not confirm is `documented`: you can edit it, but auto-tuning never
changes it. No flags are invented.

## Presets

| Preset | Contents |
|---|---|
| Quick | perf 512 tok prompt / 128 out ×3, basic quality |
| Standard | perf 512+4096 / 128+512 ×3, long context 4–32Ki, prefix cache, 1/2/4 agents, basic + agent quality |
| Deep | perf 512/2048/8192 ×5, long context up to the configured max, cache, 1–8 agents ×2, all quality, 5 min stability |
| Custom | any of the above sections with your own values (validated and clamped) |
| Screening | short per-candidate suite used by auto-tuning |

Before a run starts, the UI shows the number of tests, requests and tokens and an
estimated time. The estimate uses this target's previous run when one exists.

### What is measured

- **Prefill and decode separately.** llama.cpp `timings` are used when the engine
  reports them (`source: engine`). Otherwise the client estimates them from time to
  first token and the token stream (`source: client`). Each value is stored with its
  source.
- **p50/p95.** p95 is shown only from 5 samples up. `—` means unavailable, not zero.
- **Long context.** Real code, docs and prose prompts on a binary ladder (1Ki, 4Ki,
  8Ki…) up to the configured maximum. Needles are placed at 10/50/90 % of the prompt,
  and a final instruction must be followed. Each point records loads, generates, passes
  quality and stable separately.
- **Cache.** The same long prefix with different suffixes, reported as the gain in
  time to first token.
- **Multi-agent.** Concurrent agents with their own history, reporting aggregate and
  per-agent t/s, fairness and the recommended agent count.
- **Coding and quality.** Versioned fixtures (coding, tools, structured output,
  instructions, reasoning, Polish). Generated code runs only in the sandbox. Validators
  are deterministic; no LLM judges.
- **Memory and stability.** RAM, VRAM, swap, GPU temperature and power over time.
  Stability is judged by the growth of the engine's own resident memory (RSS);
  system-wide RAM growth is reported but not used.

### Safety limits

A test stops with a failure class when available RAM drops below 2048 MiB, free VRAM
drops below 256 MiB, swap grows by more than 2048 MiB, or the GPU is hotter than
90 °C. Defaults also cap one test at 3600 s and one request at 600 s; all limits are
editable per run. An unknown value (no sensor) never trips a limit.

The failure classes are `gpu_oom`, `ram_exhausted`, `backend_memory_guard`,
`startup_failed`, `api_timeout`, `process_crash`, `invalid_output`,
`unsupported_config`, `safety_abort`, `user_cancelled`, `http_error` and
`connection_error`.

## Auto-tuning

Auto-tuning restarts the engine for every candidate, so it starts only after you tick
**Allow controlled restarts**. It never tries a full Cartesian product:

- **A** baseline (the current settings)
- **B** feasibility: startup plus a smoke request, inside every evaluation
- **C** one parameter at a time
- **D** pairwise combinations of the promising values
- **E** long context, **F** concurrency
- **G** quality and stability on the finalists
- **H** repeated confirmation of the best result against the baseline

The run is bounded by **Max configurations** and **Time budget**. When it ends, or when
you cancel it, the original settings and running state are restored.

## Recommendations

Recommendations are produced for these profiles: Coding Agent, Max Performance,
Balanced, Low Memory, Long Context, Multi-Agent, Background Dev, Gaming and Custom
(your own weights and constraints).

- Candidates that break a hard constraint are excluded, for example too little free
  RAM or VRAM, quality below the minimum, or failed stability.
- The rest are scored on normalized metrics.
- Each card shows the score, confidence, Pareto membership, the deltas against the
  baseline, the trade-offs, and what was not measured (for example `incomplete`, which
  means a section did not run).

## Apply, preview and rollback

1. **Preview & apply** on a recommendation (or a configuration in Comparison) shows
   current and recommended values, whether a restart is needed, and warnings.
2. Choose one of three actions:
   - **Apply settings only** writes the manager's own storage
     (`services.json` `default_params`, or `basalt_models.json`). A stopped service
     stays stopped.
   - **Apply & restart** also restarts the engine.
   - **Apply & validate** restarts and runs a smoke check. If the restart or the
     validation fails, the previous settings are restored automatically.
3. A backup is written first. Every apply is recorded in
   `~/logs/benchcenter/apply-history.json`, with the newest 500 entries kept.
4. **Rollback.** The History tab lists earlier applies. Restore one with *settings
   only* or *restore & restart*. A target is locked while a run or an apply uses it.

## Comparison, history, export

- **History** lists every run with search, status filter, sorting, favourites,
  rename/tags and delete. Runs from the old GuideLLM (`~/logs/benchmarks`) and
  basalt-bench (`~/logs/basalt-bench`) archives are listed read-only; their files are
  never changed.
- **Comparison** puts selected runs or configurations side by side, including the
  legacy archives, labelled by source. Their numbers are converted to the Center's
  units (`benchcenter/legacy.py`): GuideLLM decode is 1000 / inter-token latency and
  TTFT comes from the synchronous (concurrency 1) level, prefill is estimated as
  prompt tokens / TTFT, and output tok/s under concurrent requests counts only as
  aggregate throughput (`aggregate_tps_best`). basalt-bench prefill is the longest
  `pp` test. Intel brains/tools reports keep their quality scores on their own card
  and are not offered for comparison.
- **Older runners** run from the Overview tab (`POST /api/benchcenter/legacy/run
  {target, suite}`, `benchcenter/legacy_suites.py`): GuideLLM quick/full,
  Brains, Tools and LiveBench for services, basalt-bench quick/full for Basalt
  models. The Center calls the manager's own endpoints (`/api/benchmarks/run`,
  `/api/basalt/bench`), so the same installer job runs and writes the same
  archive file, and `/api/benchmarks/scores` keeps working unchanged. The run
  gets a native record whose `legacy.file` points at that archive (History lists
  it once, as that record), its progress follows the job log, **Cancel** stops
  the job, and the archive's numbers fill the record when the job ends.
  Services must be running; basalt-bench needs the Basalt server stopped.
- **Summary** (`GET /api/benchcenter/summary`) gives, per service, the newest
  finished run that measured something, across Center runs and the legacy archives
  (`latest`), and the newest one from each source (`by_source`: `benchcenter`,
  `guidellm`, `basalt-bench`), newest service first. Legacy basalt-bench rows are
  grouped by model. Intel reports have no performance numbers and are left out.
  `running` lists the runs going on now with their target, stage, percent and ETA.
  It is meant for the dashboard's Benchmarks card.
- **Export** downloads a run or a single configuration as JSON with secrets removed
  (whole-key matching, so `max_tokens` survives).
- Runs are stored in `~/logs/benchcenter/<run id>.json`, together with `.progress.json`,
  `.log` and `.cancel` files.
- **Reconnect.** A run keeps going if the browser is closed. Reopening the centre
  reattaches to the live progress and log, and **Cancel** works from any tab.

Override the storage locations with `BENCHCENTER_DIR` and `BENCHCENTER_LEGACY_HOME`
(the tests use them).

## Tests

```
.venv/Scripts/python.exe -m pytest -q tests/test_benchcenter_core.py tests/test_benchcenter_integration.py tests/test_benchcenter_legacy.py tests/test_benchcenter_summary.py tests/test_benchcenter_legacy_suites.py
```

The tests run against `tests/bench_mock.py`, a mock OpenAI-compatible engine with
llama.cpp `timings`, configurable failures and fake GPU telemetry. No real engine is
started and no model is downloaded.

## Needs real hardware

The mock proves the logic but not the numbers. Check these against real engines:

- Engine timings and prefill/decode values from a real llama.cpp and Basalt build.
- The KV cache types and performance presets accepted by your build.
- Behaviour near the memory limits, and the sustained-load stability window.
- GPU power and energy per token from `nvidia-smi` or the manager's `/api/gpu`. On
  other vendors these show `—`.
