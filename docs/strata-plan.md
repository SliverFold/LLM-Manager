# Strata: make it usable, expose CPU + RAM on the service card, and fix the slowness

Investigation notes + proposed plan. **No code has been changed for any of this yet** — this
document is for review. Everything marked *verified* was read out of the image, the engine log,
or the current working tree (HEAD `913c31c`).

---

## 0. The host we are targeting (verified just now)

| | |
|---|---|
| CPU | Ryzen 7 5800X3D, 8 cores / 16 threads |
| RAM | 62.7 GiB total, **13 GiB available**, 38 GiB in buff/cache (49 GiB used) |
| Swap | 62 GiB (4.1 GiB in use) |
| GPU[0] | Radeon AI PRO R9700 — 31.86 GiB VRAM, **32.2 GiB currently used** |
| GPU[1] | RX 9070 — 15.92 GiB VRAM, **16.0 GiB currently used** |
| Disk | `/home` btrfs on NVMe, 405 GB free |

Both cards are full **right now**, held by the *desktop* Strata engine (host PID 11197,
RSS 37.5 GB, running 3 h 28 m):

```
~/.local/share/strata/components/engine/0.1.69-...-hip-rx9070/strata --serve
  --pack .../packs/iq3_s --native .../Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf
  --max-context 131072 --kv int8 --kv-resident 32768 --vision
  --pool-workers 7 --vram-reserve-mib 1536 --layer-split auto --batch 2 --spec 4 --mtp .../rt
```

No manager container is running (`docker ps` empty; `strata_qwen3_8_flash_next` exited 6 three
days ago). So a container service started today would begin with **zero free VRAM and ~13 GiB
free RAM** — which is the single most important fact in this document.

Model sizes on disk: Qwen3.8-Flash-Next IQ3_S = 78.2 GB of shards (+ ~5.8 GB MTP draft +
0.91 GB mmproj); Inkling-2-Mini SQ-15 = 14.35 GB; Inkling UD-IQ3_XXS = 11.66 GB.

---

## 1. What the Strata container actually accepts (verified from `0.2.24-rocm-gfx120x`)

Entrypoint `/usr/bin/tini -- /opt/strata/entrypoint.sh` (341 lines) builds
`strata launch --no-tui --access lan --port $PORT --data-dir /data/Strata-data --preset docker`.
The env names it reads (grep-verified in the extracted script):

| ENV | if unset | effect on speed |
|---|---|---|
| `FAMILY`, `MODEL` | engine picks for the card | quant size → arena size |
| `MODEL_PATH`, `GGUF_DIR`, `ALLOW_DOWNLOAD` | — | use your own files; missing dir = exit 2, **never downloads** |
| `CONTEXT` | auto | 32k/64k/128k/256k → `--max-context`; bigger = more KV spill |
| `KV` | auto | `int8 / q4_0 / k8v4 / fp16`; fp16 ≈ 2× the memory of int8 |
| `PARALLEL` | *fit to the card* | 1 = strict single stream |
| `VISION` | auto rule | `off / on / gpu / cpu`; GPU reader wants a ≥24 GB card |
| `DRAFTING`, `DRAFT_VOCAB` | auto | speculative decode — log wording: *"about 5 GB; it makes answers about twice as fast"* |
| `GPU` / `GPUS` | engine's choice | card list, **first card = main** |
| `GPU_ROLES` | — | `1=main,0=helper`, unnamed cards = off (mutually exclusive with `GPU`) |
| `TUNE` (`quick/thorough/skip`), `RETUNE`, `TUNE_ALLOW_SMALL` | **no tuning at all** | per-card expert cache / prefill / spec depth |
| `STRATA_SET` | — | `"key=value key=value"` → repeated `--set`; unknown names warn, they do not fail |

**Explicitly ignored** (entrypoint line 91 warns and drops them):
`HOST, LOW_RAM, REINSTALL, RESIDENT_BUDGET_GIB, KV_STREAMING, LAYER_SPLIT, CONFIG`.
So CPU/RAM tiering is **not** first-class container config — it only reaches the engine through
`STRATA_SET` (or `--set`). That is the mechanism every new "CPU + RAM" knob must use.

The engine flags that knob can carry (all present in the shipped terminal sources / 431-flag dump):

`--resident-budget-gib N` (GiB of experts pinned in RAM) · `--ram-keep-gib N` (leave this much
free before the arena is touched) · `--resident-cpu-experts` · `--mmap-experts` (read from file,
slowest tier, **same answers**) · `--ssd-experts --ram-experts-gb N` · `--expert-cache auto|N` ·
`--kv-resident N` · `--kv-offload` / `--kv-streaming` · `--layer-split auto` · `--pcie-frac` ·
`--vram-reserve-mib N` · `--numa` · `--pool-workers N / --pool-cores / --host-core` ·
`--spec / --mtp / --drafting` · `--prefill` · `--batch` · `--prompt-cache-spread`.

The engine's own RAM rule (`setup.py:4068` in the image):
`resident_budget = round(RAM) − 17 − ceil(KV ram)` → **47 GiB on a clean 64 GiB box**
(older 0.2.16 rule was −24 → 40 GiB; migrated by `ram_budget_move.py`).

---

## 2. Why the previous run was "extremely slow" (evidence, ranked)

The slow run was the **desktop engine**, not a manager container (`/home/j/.local/share/strata/install/strata-iq3_s.log`,
2.31 MB, 13,472 lines, sessions 11-28 → 12-02). Steady-state decode was actually fine —
median **64.5 tok/s** (p05 24.8 / p95 83.8, n=1636). What made it crawl:

1. **AMD driver GPU pauses — 280 events, 522 seconds total, worst single pause 105 s.**
   > `GPU work paused by the graphics driver: 398729 ms since the engine started … (the AMD
   > driver pauses all of the engine's GPU work while Linux moves memory the GPU uses)`
   Two pinned VRAM allocations + ~37 GiB of page cache on a 62.7 GiB box is exactly the
   condition that triggers it.
2. **RAM shortage forced the mmap/file expert tier on every start, plus a 20 s wait.**
   > `the expert arena needs 54.84 GiB of RAM, with the 8.00 GiB --ram-keep-gib asks to leave
   > free and 47.26 GiB is available (7.59 GiB short, after waiting)): this run reads the
   > experts from the file, like --mmap-experts (slower; the answers are the same)`
   The app was running with `STRATA_RAM_KEEP_GIB=8` while ~15 GiB of other host usage ate the
   headroom. It then half-recovered: `resident RAM mode: 17.58 GiB in RAM (page-locked), 6057
   in the GPU cache`.
3. **KV spill at 128k context.** `KV streaming: 32768 of 131072 cells per QSA layer in VRAM,
   K/V in 0.64 GiB of pinned RAM` with per-request VRAM hit rates of **0 % / 26 % / 58 %** on
   block reads; cold prompts read at 11–330 tok/s (`79368 tokens … in 30797 ms`).
4. **No draft layer on the container services** — the qwen service died downloading it
   (`Waiting for huggingface.co to answer (25 s so far)` ×6 → `stopped with code 6`), so it
   ran without speculative decoding ("about half as fast") and never served at all.
   `strata_inkling_2_mini_ud_iq3_xxs` failed on a GGUF size mismatch
   (11,663,310,784 ≠ 11,663,309,504 B). `strata_inkling_2_mini_sq_15` worked repeatedly.
5. **Wrong main card.** PCIe probe: GPU0 28.4 GB/s vs GPU1 6.5 GB/s → the engine scored paging
   on the second card as **×4.39** more expensive. And the container logs prove the index
   ambiguity: one run logged `Main: GPU 1 (--gpu 0)`, another `Main: GPU 2 (--gpu 1)` while the
   manager passed `GPU="0"` either way.

**What does *not* need fixing:** model load time (0.2–1.3 s per stage, 13–17 s for the pinned
complement — fine except the 20 s RAM wait), `--ulimit memlock`, `--shm-size 2g`, device
passthrough, per-service API key, absence of a cgroup memory limit (good: the entrypoint warns
when one is set, "Strata plans from the host's RAM").

**Feasibility table for this box** (arena GiB, from the image's own `gpu_fit.py` table):
Inkling-2-Mini SQ-10/15 (10.5/14.3), UD-IQ3_XXS (11.7), Inkling GSQ-RCO IQ3_S/Q4 (11–18),
Qwen3.6-35B-A3B Q4/Q6/Q8 (23/33/38) → **fit inside the 32 GB R9700 alone**.
Qwen3.8-Flash-Next IQ2_0 / IQ3_S / UD-IQ2_XS / UD-IQ3_XXS (arena **42–55**) → **GPU+RAM split,
no headroom**: realistically 30–36 GiB of experts in RAM here (not 47, because ~15 GiB is
already used). UD-Q4_K_XL (77), Q8_0 (128), Hy4-Flash SQ-64/96/128 (130/157/181), Coder IQ1_M
(60) → **do not fit this host at all** (the engine would pick `--ssd-experts`, the slowest tier).

---

## 3. What is broken in the manager today

The reason "we had it working" and "it was slow" are partly the same thing: **every Strata knob
is stored but none is reachable.**

1. **Add Service can't create a Strata service.** `StrataLoader.list_models()` emits
   `size_gb: 0.0` (`loaders/strata.py:105-115`) and the dialog filters
   `m.loader === loaderKey && (m.size_gb || 0) > 0` (`add-service-dialog.tsx:137`). The installer
   card downloads the model but has no "Create service" button. There is no strata service in
   `config/services.json` and no `mgr_strata_*` script today.
2. **No GPU/card picker on a Strata card** — the selector is gated to
   `radiance|vllm|paiton|llama_cpp` at `service-detail.tsx:1121`, even though the container always
   gets `-e GPU="…"`.
3. **The KV strip is hidden for Strata** (`service-detail.tsx:166`, plus `KV_QUANT_MAP` /
   `KV_QUANT_PARAM` at `app.py:613-622` omit it → `POST /kv-cache` 400s), although the engine
   takes `int8 / q4_0 / k8v4 / fp16`.
4. **Two visible controls are pure no-ops for Strata.** The %VRAM row writes
   `gpu_memory_utilization` and the Context Window slider writes `max_model_len`;
   `build_service` reads neither (`loaders/strata.py:143-155` reads `context`, `kv`, `vision`,
   `parallel`). Worse, `POST /context` writes `context_length` — a *third* key Strata never
   reads. So the real target (`default_params.context`) cannot be written from the UI at all.
   (llama.cpp deliberately reads `params.get('max_model_len') or params.get('context_length')` —
   that is the pattern to copy.)
5. **`vision` and `parallel` are in `param_schema` but nothing renders `param_schema` in the
   frontend**, so they can only be set by hand-editing JSON.
6. **`-e PARALLEL="1"` is emitted unconditionally**, overriding the image's own "fit to the card"
   choice → forced single-stream.
7. **`TUNE` is never set** → the preset is never tuned. And because a changed `GPU` list makes the
   entrypoint **delete** `/data/install/strata-*.json` and redo the one-time model prep, every
   card flip silently costs setup time.
8. **No `CONTEXT` cap** (loader default `auto` = up to 128k) is the exact setting that produced
   the KV-spill slowdown in §2.
9. **Nothing prevents VRAM contention** with the desktop Strata engine (PID 11197 today).
10. **Tag drift:** `IMAGE_TAG = 0.2.24-rocm-gfx120x` (`loaders/strata.py:17`) vs
    `install_strata.sh` default `0.2.20` vs `uninstall_strata.sh` hardcoded `0.2.20` vs
    `strata_download_model.sh` picking `docker images … | head -1` (the failed qwen download ran
    on 0.2.22).
11. **Download/Delete disagree with where the container keeps models.** They inspect only the
    desktop app's `~/Documents/Strata/Models` (`installer.py:805-838`, `2794-2830`) and never the
    `strata-data-*` volumes, so a model downloaded by the card is offered again, and Delete never
    frees the space it took. `remove_service` also leaves the volume behind
    (`app.py:2400-2445`) while the delete guard blocks removal while *any* strata service exists.
12. `strata_download_model.sh` hardcodes `SCRIPTS_DIR=/home/j/Desktop/AI/vllm-model-manager-/scripts`
    (this checkout is `/home/j/LLM-Manager`), passes no GPU env, and `docker kill`s the container
    after 4 h of polling.
13. `docker logs -f` without `-t` → no timestamps in `~/logs/strata_*.log`, which made §2 much
    harder to diagnose than it needed to be.

The plumbing that will make the fix cheap (*verified*): on Start, for any service with a `model`
field, `app.py:2242-2279` **regenerates** the script from `default_params` + every field named in
`param_schema`. So a knob that lands in `param_schema` + `default_params` + the `docker run` env
block flows through with no new start-path code.

---

## 4. The plan

### Phase 0 — stop the bleeding (backend only, small diff, no UI)
1. **Contention guard on Start.** Before launching a strata container, look for another process
   holding VRAM (the desktop engine pattern `~/.local/share/strata/components/engine/*/strata --serve`)
   and, if found, refuse with a clear message naming the PID, its RSS and its VRAM, and offer a
   "stop it" action. *(Open question 2: auto-stop vs warn-and-require-confirm.)*
2. **Make `build_service` honest** (`loaders/strata.py:143-155`):
   - read `context` **or** `max_model_len` **or** `context_length` (llama.cpp pattern) so the
     existing card slider finally works;
   - default `CONTEXT` to a deliberate cap for this box (**65536**, see open question 4);
   - emit `PARALLEL` only when the user actually chose it (stop forcing 1);
   - emit `TUNE=quick` on a fresh preset and `RETUNE=1` when the card list changed;
   - support `GPU_ROLES="main=…, helper=…"` instead of a bare `GPU` csv (fixes §2.5);
   - add one `STRATA_SET="…"` line assembled from an allow-list in `default_params`
     (`resident-budget-gib`, `ram-keep-gib`, `resident-cpu-experts`, `mmap-experts`,
     `ssd-experts`, `expert-cache`, `kv-resident`, `vram-reserve-mib`, `pool-workers`,
     `numa`, `drafting`). Unknown names are warnings, so this fails safe.
   - echo the same keys into the returned `default_params` (lines 207-214) so they survive the
     Start merge.
3. **Sane RAM defaults instead of the desktop app's `ram-keep-gib 8`:** compute the budget with
   the engine's own rule (`RAM − 17 − kv_ram`) and clamp it by what is *actually* available at
   start time, so we never ask for 54.84 + 8 GiB on a 62.7 GiB box.
4. **Logs:** add `-t` to `docker logs -f`, and tail
   `/data/state/strata/launch/docker.setup.log` from the volume into the service log on failure
   (that file held the answer to the exit-6 mystery).

### Phase 1 — the service card (this is the "expose CPU and RAM" ask)
Order matches the other cards we just reworked: **card selector → %VRAM/memory → KV → Context →
new Memory & CPU block.**
- Card selector: include `strata` in the gate at `service-detail.tsx:1121` (it already persists
  through `POST /gpus`); render it as **main card + helper card** (roles) rather than a bare list.
- KV strip: add `strata` to `kvQuantSupported` (166) and to `KV_QUANT_MAP`/`KV_QUANT_PARAM`
  (`app.py:613-622`) with the engine's set: `int8 / q4_0 / k8v4 / fp16`.
- New **Memory & CPU** row (labels in `lib/i18n.tsx`, all 9 languages), each mapped 1:1 to the
  verified knobs:
  | Control | Where it lands |
  |---|---|
  | Experts in RAM (GiB, or *auto* = engine rule) | `STRATA_SET resident-budget-gib=` |
  | Leave free for the system (GiB) | `STRATA_SET ram-keep-gib=` |
  | Expert placement: GPU / RAM / CPU-resident / file (slowest) | `expert-cache` + `resident-cpu-experts` / `mmap-experts` / `ssd-experts` |
  | KV kept in VRAM (cells) | `STRATA_SET kv-resident=` |
  | CPU worker threads (*auto* = engine picks; 8C/16T here) | `STRATA_SET pool-workers=` |
  | Draft layer (auto / mtp / off) | `-e DRAFTING` |
  | Vision placement (on / gpu / cpu / off) | `-e VISION` |
  | Parallel streams (*auto* = fit to card) | `-e PARALLEL` |
  Save through one new merge endpoint cloned from `/api/service/<key>/context` (`app.py:461-494`)
  that writes exactly the keys `build_service` reads; the card already gets them back from
  `GET /config`.
- **Fit readout before the surprise:** one endpoint that runs `strata launch --plan` in a throwaway
  container (or our own estimate from the `gpu_fit.py` arena table + `free`) and prints
  "arena 50.3 GiB · RAM budget 34 GiB · KV 1.9 GiB · fits GPU+RAM, no mmap" — plus a red line when
  it would fall to the file/SSD tier. Also add `strata` to the card's estimate effect
  (`service-detail.tsx:300`) and to `_docker_claim_guard` (`app.py:1976-1990`, currently skipped).
- %VRAM row: either wire it honestly (map it to `vram-reserve-mib`, the engine's real knob —
  1536 MiB in the observed run) or hide it for Strata. Recommend wiring it, since hiding a control
  the user sees as "working" is worse.

### Phase 2 — installer card
- **Create service** button next to Download when a downloaded model has no service (and fix
  `list_models()` `size_gb: 0.0` → real GB from `STRATA_MODELS[...]['size']` so Add Service works
  too).
- One source of truth for model files (open question 1) instead of "desktop dir vs per-service
  volume", then make Download/Delete act on whichever it is; delete the volume on Remove
  (with confirmation) so the 84 GB an IQ3_S install costs actually comes back.
- Kill the tag drift: single `IMAGE_TAG` shared by `loaders/strata.py`, `install_strata.sh`,
  `uninstall_strata.sh`; pin the download script's tag instead of `| head -1`; fix the stale
  `SCRIPTS_DIR`; give the download container an explicit GPU.
  Manager side done: one version pin (`IMAGE_VERSION`) plus a family resolved per card
  (`host_family()` → cuda13 with driver 580+/cuda12 on NVIDIA, rocm-gfx120x/110x/1151 on AMD,
  sycl), shared by the loader, the start script's device flags, the install job and the uninstall
  script. The download script still chooses its own tag — the model download flow is deliberately
  untouched.
- The strict delete guard ("any strata service exists") should key off *running/using* services,
  not mere existence.

### Phase 3 — host hygiene (outside the manager, worth doing regardless)
Only one Strata engine at a time (the desktop app and a container cannot coexist on 48 GiB of
VRAM + 63 GiB of RAM); cap context at 32–64k unless `kv-resident ≥ context`; verify the MTP draft
layer is present before judging speed; keep the draft/mtp dir on NVMe (it is).

---

## 5. How we'll know it got faster (measurable, from the existing logs)

Baseline from `strata-iq3_s.log`: decode median **64.5 tok/s**, p05 24.8; cold prompt reads
11–330 tok/s; **280 driver pauses totalling 522 s**; 20 s mmap-fallback wait per start; KV VRAM
hits 0–58 %. Success criteria: no `reads the experts from the file` line at all, no `GPU work
paused by the graphics driver` event above ~1 s, KV VRAM hit rate > 90 %, and the container
service reaching `Strata is serving.` Add `-t` logging so a rerun can be timed honestly.

---

## 6. Open questions before I start

1. **Where should models live?** One shared host dir mounted into every container
   (`GGUF_DIR`/`MODEL_PATH` + `ALLOW_DOWNLOAD=1`, one 84 GB copy total, matches what the desktop
   app already has) — or keep today's per-service `strata-data-*` volumes (isolated, but N copies
   and invisible to Download/Delete)? *Recommendation: shared host dir.*
2. **The desktop engine squatting both cards:** should the manager auto-stop it before starting a
   Strata container, or just refuse and tell you? *Recommendation: refuse, with a one-click "stop
   it and start".*
3. **How much of `STRATA_SET` on the card?** The 9 controls in §4, or also a raw
   "advanced engine settings" text field (fails safe — unknown names only warn)?
4. **Context default** 65536 on this box (fast, KV stays resident) vs keeping auto/128k (long
   context, spills)?
5. **Phase order:** ship Phase 0 alone first (biggest speed win, backend only), or do 0+1 together
   so the new knobs arrive with the fix?
