#!/usr/bin/env python3.14
"""Download one ComfyUI catalog model into <models_dir>.

Args: <models_dir> <files-json>   (files-json from installer.COMFY_MODELS:
list of [repo, path-in-repo, dest-relative-to-models/])

Each file is fetched with the huggingface_hub CLI (system python — the
~/.local/bin/hf shim has a broken shebang; token in ~/.huggingface/token
covers auto-gated repos like Stable Audio Open), staged in a temp dir, then
moved to the exact destination (the catalog's dest may rename the file, e.g.
model.safetensors -> stable_audio_open_1.0.safetensors). Existing files are
skipped, so re-running an interrupted download resumes for free.
"""
import json
import os
import shutil
import subprocess
import sys

# The image interpreter is what carries huggingface_hub on Linux; on Windows
# that path does not exist and the manager launches this script with its own
# venv python, which has the CLI from requirements.txt. Same rule as
# download_media_model.py — the two must not drift.
PY = sys.executable if os.name == 'nt' else '/usr/bin/python3.14'


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    models_dir = sys.argv[1]
    files = json.loads(sys.argv[2])
    stage_root = os.path.join(models_dir, '.comfy_dl_tmp')
    os.makedirs(stage_root, exist_ok=True)
    failed = []
    for i, (repo, src, dest) in enumerate(files, 1):
        target = os.path.join(models_dir, dest)
        if os.path.exists(target):
            print(f'[{i}/{len(files)}] {dest} — already present, skipping')
            continue
        stage = os.path.join(stage_root, f'{i:02d}')
        os.makedirs(stage, exist_ok=True)
        print(f'[{i}/{len(files)}] {repo} :: {src} -> {dest}', flush=True)
        r = subprocess.run(
            [PY, '-m', 'huggingface_hub.cli.hf', 'download', repo, src,
             '--local-dir', stage],
            env=dict(os.environ, HF_HUB_ENABLE_HXET='0'),
        )
        got = os.path.join(stage, src)
        if r.returncode != 0 or not os.path.exists(got):
            failed.append(f'{repo} :: {src}')
            print(f'  FAILED downloading {src} (exit {r.returncode})', flush=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.move(got, target)
        size = os.path.getsize(target)
        print(f'  saved {target} ({size / 1e9:.2f} GB)', flush=True)
    shutil.rmtree(stage_root, ignore_errors=True)
    if failed:
        print('FAILED: ' + ', '.join(failed))
        return 1
    print('All files in place.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
