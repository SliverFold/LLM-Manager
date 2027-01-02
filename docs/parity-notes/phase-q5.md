# Phase Q.5 — the five download jobs (`*_download`)

Landed in `crates/manager-server/src/installer_jobs.rs` behind
`MANAGER_JOBS_OWNER=shell`, like every other job family. Gate:
`tests/test_shell_parity_phase_q5.py`.

| Route | Script | argv shape |
|---|---|---|
| `media/download` | `download_media_model.py` (SYSTEM_PY) | `<slug> --files-json '<json.dumps triples>' --dest <models dir>`; a `gallery` entry instead runs `<slug> --gallery <name> --dest <backend dir>` |
| `comfyui/download` | `download_comfyui_model.py` (SYSTEM_PY) | `--model <slug> --dest <checkout>/models/checkpoints` |
| `paiton-download` | `install_paiton.sh` (bash) | `<model or 'qwen38'> <port or ''> --download-only` |
| `radiance/download` | `install_radiance.sh` (bash) | `--download <model name> <repo> <file>` — the install script's download mode, not a separate script |
| `strata/download` | `strata_download_model.sh` (bash) | `<family> <model> <volume> <service_key>` |

## Why the tables are generated

Q.4 hand-mirrored its catalog and the oracle caught drift on the first
regeneration. Media and strata are bigger, and they carry fields the jobs branch
on — `gallery`, `managed`, per-model `dest` — plus astral display names
(`✨✨`, `🙂`) whose 64-char truncation has to match python's code-point slice.
So `tools/gen_model_catalog.py` now emits those tables as well
(`MEDIA_BACKENDS`, `MEDIA_MODELS` 18 groups / 65 entries, `RADIANCE_MODELS` 25,
`STRATA_MODELS` 26, the ComfyUI catalog and candidates) into
`crates/manager-server/src/model_catalog_gen.rs`, and
`.venv/bin/python tools/gen_model_catalog.py --check` re-renders and exits 1 on
drift. The hand-ported radiance table was deleted in favour of the generated one.
installer.py imports cleanly (no Flask on that import path).

## Behaviour worth remembering

- The two `.py` download scripts run under the **SYSTEM_PY absolute path**
  (`/usr/bin/python3.14`); env PATH does not apply.
- `download_media_model.py` takes the file list as **one argument**:
  `json.dumps([(path, filename, subdir)], ensure_ascii=True)` — tight brackets,
  `": "` and `", "` inside, lowercase `\u00xx`, astral as a UTF-16 surrogate pair.
  Reproduced by `py_json_files`, and the harness compares the string.
- ComfyUI resolves its checkout by an existing `main.py`
  (`~/ComfyUI-Shared` → `~/comfyui` → `~/ComfyUI` → `~/stable-diffusion-webui`)
  **before** validating the `dir` param (no spaces/metachars, must be under home).
- Strata resolves `data_dir` from `strata/config.yaml` (else `~/.strata`) and
  stops an existing service only when `config/services.json` has a *truthy* entry;
  `make_service_key` is `loader + '_' + slug`, cut to 40 code points of the whole
  key.
- Paiton with no `model` pulls `vllm` (the startup guard), and
  `vllm`/`llamacpp`/`vllm-radiance` share `~/models/vllm`. A non-string `model`
  reaches python's `Popen` and dies with TypeError *after* registration — the
  mirror registers the job, then fails with the same message.
- 409 texts keep python's quirks: `repr()` for strata (`null` → `''`), `str(None)`
  for radiance's null body value, `'media'` for an empty slug, display name (not
  "Unknown") for `managed: false` entries.
