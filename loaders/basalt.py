"""Basalt loader — Basalt's OpenAI-compatible server on .basalt packs (NVIDIA Blackwell).

The Basalt engine itself is installed by the Backend Installers card (media
backend 'basalt', ~/basalt). That card can also start one Basalt on :8085;
this loader turns a pack into a regular service card instead, so it gets the
card's start/stop, logs and port like the other loaders.

Each service writes its own config (basalt_config_<key>.json in the Basalt
folder), so a service never overwrites the config the media card's Start uses.
Per-pack engine options come from basalt_models.json, the same file the
Basalt card edits (basalt_tools.load_options); the card's context slider
(max_model_len) overrides the saved max-context.
"""
import json
import os
import re
from pathlib import Path

try:  # per-pack options edited on the Basalt card (not in every checkout)
    import basalt_tools
except ImportError:
    basalt_tools = None
from platform_compat import IS_WINDOWS, ps1_start, ps1_stop
from .base import Loader, expand, load_platform_config, pid_file, write_scripts

EXE = 'basalt.exe' if IS_WINDOWS else 'basalt'


def basalt_dir():
    """Basalt install folder (platform.json 'basalt_dir', default ~/basalt)."""
    d = expand(load_platform_config().get('basalt_dir', '~/basalt'))
    return os.path.normpath(d)


def basalt_exe(d=None):
    d = Path(d or basalt_dir())
    for cand in (d / 'bin' / EXE, d / EXE):
        if cand.is_file():
            return str(cand)
    return None


class BasaltLoader(Loader):
    key = 'basalt'
    name = 'Basalt (.basalt packs, NVIDIA Blackwell)'
    requires_model = True
    # 8085 is the media card's Basalt; services start one port above.
    default_port = 8086
    # Engine options (KV format, speculation, reserves...) are edited per pack
    # on the Basalt installer card; context is the service card's slider.
    param_schema = []

    def detect(self):
        exe = basalt_exe()
        if not exe:
            return {'installed': False, 'version': None,
                    'detail': f'no {EXE} in {basalt_dir()} — install Basalt in Backend Installers'}
        return {'installed': True, 'version': None, 'detail': f'binary: {exe}'}

    def list_models(self):
        mdir = Path(basalt_dir()) / 'models'
        out = []
        for p in sorted(mdir.glob('*.basalt')) if mdir.is_dir() else []:
            out.append({'name': p.name, 'path': str(p),
                        'size_gb': round(p.stat().st_size / 1024 ** 3, 2),
                        'format': 'basalt', 'source': 'basalt'})
        return out

    def _resolve(self, model):
        if os.path.isabs(model) or os.path.exists(model):
            return model
        for m in self.list_models():
            if m['name'] == model or m['name'].startswith(model):
                return m['path']
        return model

    def build_service(self, key, model, params):
        d = basalt_dir()
        exe = basalt_exe(d)
        if not exe:
            raise FileNotFoundError(f'{EXE} not found in {d} — install Basalt in Backend Installers first')
        pack = self._resolve(model or '')
        if not pack or not os.path.isfile(pack):
            raise FileNotFoundError(f'Basalt pack not found: {pack} — download it on the Basalt installer card')
        venv_py = os.path.join(d, '.venv', 'Scripts', 'python.exe')
        if IS_WINDOWS and not os.path.isfile(venv_py):
            raise FileNotFoundError("Basalt's Python server packages are missing — click Update on the "
                                    'Basalt installer card (it creates the venv), then add the service again')
        gpus = params.get('gpus') or [0]
        port = int(params.get('port') or self.default_port)
        pack_name = os.path.basename(pack)

        opts = dict(basalt_tools.load_options(d, pack_name)) if basalt_tools else {}
        ctx = params.get('max_model_len') or params.get('context_length')
        if ctx:
            opts['max-context'] = int(ctx)
        cfg = os.path.join(d, f'basalt_config_{key}.json')
        conf = {'version': 2, 'models': [{'model': pack, **opts}], 'server': {'port': port}}
        with open(cfg, 'w', encoding='utf-8') as f:
            json.dump(conf, f, indent=2)

        log_file = os.path.expanduser(f'~/logs/basalt_{key}.log')
        os.makedirs(os.path.dirname(log_file), exist_ok=True)
        devices = ','.join(map(str, gpus))
        msg = f'basalt {pack_name} starting on port {port} (log: {log_file})'
        if IS_WINDOWS:
            args = f'serve --config "{cfg}" --python "{venv_py}"'
            pidf = pid_file(key)
            start = ps1_start(exe, args, {'CUDA_VISIBLE_DEVICES': devices}, log_file, pidf, msg)
            stop = ps1_stop(pidf, EXE, cfg, f'basalt {key} stopped')
        else:
            start = f"""#!/usr/bin/env bash
set -euo pipefail
mkdir -p "$(dirname {log_file})"
cd "{d}"
CUDA_VISIBLE_DEVICES={devices} nohup "{exe}" serve --config "{cfg}" > {log_file} 2>&1 &
echo "{msg}"
"""
            stop = f"""#!/usr/bin/env bash
pkill -f "serve --config {cfg}" 2>/dev/null || true
echo "basalt {key} stopped"
"""
        start_path, stop_path = write_scripts(start, stop, key)
        service = {
            'name': f'{pack_name} (Basalt)',
            'start_script': start_path,
            'stop_script': stop_path,
            # psutil reports the exe's full path and unquoted args.
            'process_pattern': r'basalt(?:\.exe)?"? serve --config "?' + re.escape(cfg),
            'log_file': log_file,
            'loader': self.key,
            # No 'model_path': start_service treats a service with one as a
            # vLLM card and launches `vllm serve` instead of this script.
            'generated': True,
            'default_params': {'gpus': gpus, 'port': port},
        }
        return {'service': service, 'start_script': start_path, 'stop_script': stop_path}
