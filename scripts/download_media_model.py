#!/usr/bin/env python3.14
"""Download one media-backend catalog model into <models_dir>.

Args: <models_dir> <files-json>   (files-json from installer.MEDIA_MODELS:
list of [repo, path-in-repo, dest-relative-to-models_dir])

Same staging logic as download_comfyui_model.py, plus two media-catalog
forms: when path-in-repo is a repo SUBFOLDER (no file extension) the whole
subfolder is fetched, and when it is empty the whole repo is fetched. The
whole subfolder lands at dest (keeping its name). Existing files are
skipped, so re-running an interrupted download resumes for free.
"""
import json
import os
import shutil
import subprocess
import sys
import time

PY = sys.executable if os.name == 'nt' else '/usr/bin/python3.14'
PROGRESS_EVERY = 5.0  # seconds between progress lines in the job log


def _remote_size(repo, src):
    """Bytes of one repo file (None for folders, whole repos or no network)."""
    if not src:
        return None
    try:
        from huggingface_hub import HfApi
        info = HfApi().get_paths_info(repo, [src])
        return getattr(info[0], 'size', None) if info else None
    except Exception:
        return None


def _tree_bytes(path):
    """Bytes under path. os.stat reads the open file's real size; a directory
    listing on Windows shows a stale size for a file still being written."""
    total = 0
    for root, _dirs, fs in os.walk(path):
        for f in fs:
            try:
                total += os.stat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _download(args, stage, expected):
    """Run `hf download`, printing progress lines: hf draws its own bar only on
    a terminal, so a job log would otherwise show nothing for the whole run."""
    proc = subprocess.Popen(args, env=dict(os.environ, HF_HUB_ENABLE_HXET='0'))
    start = last_t = time.time()
    last_b = 0
    while True:
        try:
            return proc.wait(timeout=PROGRESS_EVERY)
        except subprocess.TimeoutExpired:
            pass
        now = time.time()
        b = _tree_bytes(stage)
        speed = (b - last_b) / max(now - last_t, 1e-6) / 1e6
        last_b, last_t = b, now
        done = f'{b / 1e9:.2f}'
        if expected:
            pct = min(100.0, 100.0 * b / expected)
            line = f'  {done} / {expected / 1e9:.2f} GB ({pct:.0f}%)'
            if speed > 0:
                line += f', {speed:.0f} MB/s, ~{(expected - b) / (speed * 1e6) / 60:.0f} min left'
        else:
            line = f'  {done} GB'
            if speed > 0:
                line += f', {speed:.0f} MB/s'
        print(line + f' [{(now - start) / 60:.0f} min]', flush=True)


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    models_dir = sys.argv[1]
    files = json.loads(sys.argv[2])
    stage_root = os.path.join(models_dir, '.media_dl_tmp')
    os.makedirs(stage_root, exist_ok=True)
    failed = []
    FILE_EXTS = ('.safetensors', '.bin', '.pt', '.ckpt', '.gguf', '.json',
             '.yaml', '.yml', '.onnx', '.model', '.txt', '.py', '.wav', '.basalt')
    for i, (repo, src, dest) in enumerate(files, 1):
        target = os.path.join(models_dir, dest)
        is_dir = (not src) or (not src.lower().endswith(FILE_EXTS))
        if is_dir and os.path.isdir(target) and any(os.scandir(target)):
            print(f'[{i}/{len(files)}] {dest} — already present, skipping')
            continue
        if not is_dir and os.path.exists(target):
            print(f'[{i}/{len(files)}] {dest} — already present, skipping')
            continue
        stage = os.path.join(stage_root, f'{i:02d}')
        os.makedirs(stage, exist_ok=True)
        args = [PY, '-m', 'huggingface_hub.cli.hf', 'download', repo]
        args += ([src] if src else ['--repo-type', 'model'])
        args += ['--local-dir', stage]
        print(f'[{i}/{len(files)}] {repo} :: {src or "<whole repo>"} -> {dest}', flush=True)
        rc = _download(args, stage, None if is_dir else _remote_size(repo, src))
        if rc != 0:
            failed.append(f'{repo} :: {src}')
            print(f'  FAILED downloading {src or repo} (exit {rc})', flush=True)
            continue
        os.makedirs(os.path.dirname(target) or '.', exist_ok=True)
        total = 0
        # An extension missing from FILE_EXTS still downloads as one file:
        # handle it as a file instead of failing and wiping it with the stage.
        if is_dir and src and os.path.isfile(os.path.join(stage, src)):
            is_dir = False
        if is_dir:
            sub = os.path.join(stage, src) if src else stage
            if not os.path.isdir(sub):
                failed.append(f'{repo} :: {src}')
                print(f'  FAILED: {src or repo} not found in download output', flush=True)
                continue
            if src:
                shutil.move(sub, target)
            else:
                os.makedirs(target, exist_ok=True)
                for name in os.listdir(stage):
                    if name in ('.git', '.cache'):
                        continue
                    shutil.move(os.path.join(stage, name), os.path.join(target, name))
            for root, _dirs, fs in os.walk(target):
                for f in fs:
                    total += os.path.getsize(os.path.join(root, f))
            print(f'  saved {target}/ ({total / 1e9:.2f} GB)', flush=True)
        else:
            got = os.path.join(stage, src)
            if not os.path.exists(got):
                failed.append(f'{repo} :: {src}')
                print(f'  FAILED: {src} not found in download output', flush=True)
                continue
            shutil.move(got, target)
            total = os.path.getsize(target)
            print(f'  saved {target} ({total / 1e9:.2f} GB)', flush=True)
    shutil.rmtree(stage_root, ignore_errors=True)
    if failed:
        print('FAILED: ' + ', '.join(failed))
        return 1
    print('All files in place.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
