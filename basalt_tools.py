"""Basalt helpers: per-model engine options, benchmark runs (basalt-bench) and,
on Windows, the OpenCode provider entry for the manager's Basalt.

Options live in <basalt dir>/basalt_models.json as {pack file name: {flag: value}}.
The flag names are Basalt's own (`--kv q4_0` on the command line is "kv": "q4_0"
in a config entry), so the same dict feeds the server config and basalt-bench.
"""
import json
import shutil
import tempfile
import os
import re
import time
from pathlib import Path

import platform_compat as pc

OPTIONS_FILE = 'basalt_models.json'

# The options the card edits. Basalt refuses an unknown name or a value the
# model does not take, so only these keys are accepted and empty means "the
# engine's default" (the key is left out).
OPTION_SCHEMA = [
    dict(key='kv', type='select', options=['int8', 'q4_0', 'k8v4', 'k8v5', 'nvfp4', 'fp16', 'fp8'],
         help='KV cache format: int8 recommended, q4_0 half of int8 memory'),
    dict(key='max-context', type='int', min=1024, max=1048576, help='context window (default 8192)'),
    dict(key='spec', type='int', min=0, max=32, help='speculation window, 0 = off'),
    dict(key='drafter', type='select', options=['dflash2', 'mtp'], help='draft model of packs with both'),
    dict(key='pool-workers', type='int', min=1, max=256, help='CPU expert pool workers'),
    dict(key='ram-reserve-mib', type='int', min=0, max=1048576, help='RAM left free (default 2048)'),
    dict(key='vram-reserve-mib', type='int', min=256, max=65536, help='VRAM left free (default 700)'),
    dict(key='max-running', type='int', min=1, max=64, help='requests at once'),
    dict(key='ple-io', type='select', options=['direct', 'ram'], help='Qwen4 n-gram table: SSD or RAM'),
    dict(key='grammar', type='select', options=['on', 'off'], help='enforce tool-call/JSON grammar'),
    dict(key='vision', type='select', options=['off', 'dynamic'], help='images and video'),
]
_SCHEMA = {o['key']: o for o in OPTION_SCHEMA}
# Server-only options: not engine flags, so basalt-bench does not get them;
# max-context is sized by basalt-bench to its own tests.
_NOT_FOR_BENCH = ('vision', 'max-context')

SUITES = {
    'quick': ['-t', 'conv,struct,prose', '-p', '16384'],
    'full': ['-t', 'conv,struct,prose', '-p', '16384,65536', '-r', '2'],
}


def clean_options(opts):
    """Validated copy of opts -> (dict, error or None). Empty values are dropped."""
    if not isinstance(opts, dict):
        return None, 'options must be an object'
    out = {}
    for k, v in opts.items():
        spec = _SCHEMA.get(k)
        if spec is None:
            return None, f'unknown option: {k}'
        if v is None or v == '':
            continue
        if spec['type'] == 'int':
            try:
                n = int(v)
            except (TypeError, ValueError):
                return None, f'{k}: not a number'
            if not spec['min'] <= n <= spec['max']:
                return None, f'{k}: must be {spec["min"]}..{spec["max"]}'
            out[k] = n
        else:
            if str(v) not in spec['options']:
                return None, f'{k}: one of {", ".join(spec["options"])}'
            out[k] = str(v)
    return out, None


def _store(d):
    p = Path(d) / OPTIONS_FILE
    try:
        data = json.loads(p.read_text(encoding='utf-8-sig'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_options(d, pack_name):
    """Saved options for one pack (file name), cleaned; {} when none."""
    opts, err = clean_options(_store(d).get(pack_name) or {})
    return opts if not err else {}


def has_options(d, pack_name):
    return pack_name in _store(d)


def save_options(d, pack_name, opts):
    """Validate and save -> (saved dict, error or None)."""
    clean, err = clean_options(opts)
    if err:
        return None, err
    data = _store(d)
    data[pack_name] = clean
    Path(d).mkdir(parents=True, exist_ok=True)
    (Path(d) / OPTIONS_FILE).write_text(json.dumps(data, indent=2), encoding='utf-8')
    return clean, None


def import_from_config(d, pack_name):
    """First start of a pack with no saved options: take the engine options of
    an existing basalt_config.json entry for the same file (a config copied
    from another setup). Keys the card does not know are left out."""
    if has_options(d, pack_name):
        return
    try:
        old = json.loads((Path(d) / 'basalt_config.json').read_text(encoding='utf-8-sig'))
        entry = (old.get('models') or [{}])[0]
    except (OSError, ValueError, AttributeError, IndexError, TypeError):
        return
    if not isinstance(entry, dict) or Path(str(entry.get('model', ''))).name != pack_name:
        return
    picked = {k: v for k, v in entry.items() if k in _SCHEMA}
    clean, err = clean_options(picked)
    if not err:
        save_options(d, pack_name, clean)


def engine_flags(opts, for_bench=False):
    """['--kv', 'q4_0', ...] in schema order."""
    out = []
    for spec in OPTION_SCHEMA:
        k = spec['key']
        if k in opts and not (for_bench and k in _NOT_FOR_BENCH):
            out += [f'--{k}', str(opts[k])]
    return out


# ---------------------------------------------------------------- benchmark

def bench_dir():
    d = Path.home() / 'logs' / 'basalt-bench'
    d.mkdir(parents=True, exist_ok=True)
    return d


def bench_exe(d):
    name = 'basalt-bench.exe' if pc.IS_WINDOWS else 'basalt-bench'
    for c in (Path(d) / 'bin' / name, Path(d) / name):
        if c.exists():
            return c
    return None


def running_basalt_pids():
    """Every basalt / basalt-bench process: the benchmark needs the GPU to itself."""
    import psutil
    pids = []
    for p in psutil.process_iter(['pid', 'name']):
        n = (p.info.get('name') or '').lower()
        if n in ('basalt', 'basalt.exe', 'basalt-bench', 'basalt-bench.exe'):
            pids.append(p.info['pid'])
    return sorted(pids)


def bench_command(exe, pack, opts, suite):
    return [str(exe), '--model', str(pack), '-o', 'json', *SUITES[suite],
            '--', *engine_flags(opts, for_bench=True)]


def summarize(report):
    """basalt-bench JSON -> {decode_tps, tests: {name: tok/s}, accept_pct}."""
    tests = {}
    acc = {}
    for row in report.get('summary') or []:
        name = row.get('test') or ''
        tests[name] = round(float(row.get('tok_s_mean') or 0), 1)
        if 'accept_pct_mean' in row:
            acc[name] = round(float(row['accept_pct_mean']), 1)
    # decode speed over the three texts, token-weighted like basalt's own row
    tok = ms = 0.0
    for r in report.get('results') or []:
        if str(r.get('test', '')).startswith('tg '):
            tok += float(r.get('tokens') or 0)
            ms += float(r.get('decode_ms') or 0)
    return {'decode_tps': round(tok / (ms / 1000.0), 1) if ms > 0 else None,
            'tests': tests, 'accept_pct': acc}


def list_results(limit=50):
    rows = []
    for f in sorted(bench_dir().glob('*.json'), reverse=True)[:limit]:
        try:
            rec = json.loads(f.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        rec.pop('report', None)  # the full detail stays in the file
        rec['id'] = f.stem
        rows.append(rec)
    return rows


def get_result(rid):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', rid or ''):
        return None
    f = bench_dir() / f'{rid}.json'
    try:
        return json.loads(f.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def new_result_path(pack_name):
    stem = re.sub(r'[^A-Za-z0-9_.-]+', '_', Path(pack_name).stem)[:60]
    return bench_dir() / f'{time.strftime("%Y%m%d-%H%M%S")}_{stem}.json'


# ---------------------------------------------------------------- OpenCode (Windows)

OPENCODE_PROVIDER = 'llm-manager-basalt'


def opencode_config_path():
    return Path(os.environ.get('OPENCODE_CONFIG') or (Path.home() / '.config' / 'opencode' / 'opencode.json'))


def _local_template(providers):
    """An existing local OpenAI-compatible provider to copy the shape from
    (package/npm key and its settings/options key) — the user's file shows
    which form their OpenCode version takes."""
    for pid, p in providers.items():
        if not isinstance(p, dict) or pid == OPENCODE_PROVIDER:
            continue
        for sk in ('settings', 'options'):
            url = str((p.get(sk) or {}).get('baseURL', ''))
            if '127.0.0.1' in url or 'localhost' in url:
                pk = 'package' if 'package' in p else ('npm' if 'npm' in p else None)
                if pk:
                    return pk, p[pk], sk
    return None


def register_opencode(model_id, display, port, opts):
    """Add or refresh the manager's Basalt provider in the user's OpenCode
    config. Other providers and the default model are left alone; the file
    is backed up before a change. Returns a short message for the toast."""
    path = opencode_config_path()
    if not path.exists():
        raise ValueError('OpenCode: no config file, skipped')
    raw = path.read_text(encoding='utf-8-sig')
    try:
        data = json.loads(raw)
    except ValueError:
        raise ValueError('OpenCode: config has comments or is not plain JSON, not changed')
    if not isinstance(data, dict):
        raise ValueError('OpenCode: unexpected config, not changed')
    if 'providers' in data and 'provider' in data:
        raise ValueError('OpenCode: config has both provider and providers, not changed')
    key = 'providers' if 'providers' in data else 'provider'
    providers = data.setdefault(key, {})
    if not isinstance(providers, dict):
        raise ValueError('OpenCode: unexpected provider section, not changed')
    tpl = _local_template(providers)
    if tpl:
        pkg_key, pkg, settings_key = tpl
    elif key == 'providers':
        pkg_key, pkg, settings_key = 'package', '@opencode/ai/providers/openai-compatible', 'settings'
    else:
        pkg_key, pkg, settings_key = 'npm', '@ai-sdk/openai-compatible', 'options'
    ctx = int(opts.get('max-context') or 8192)
    out = min(16384, ctx // 4)
    entry = {
        'name': 'Basalt (LLM-Manager)',
        pkg_key: pkg,
        settings_key: {'baseURL': f'http://127.0.0.1:{port}/v1'},
        'models': {model_id: {'name': f'{display} (Basalt, LLM-Manager)',
                              'limit': {'context': ctx, 'input': ctx - out, 'output': out}}},
    }
    if providers.get(OPENCODE_PROVIDER) == entry:
        return f'OpenCode: {OPENCODE_PROVIDER}/{model_id} already set'
    providers[OPENCODE_PROVIDER] = entry
    backup = path.with_name(path.name + '.llm-manager.bak')
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as output:
        staged = Path(output.name)
        try:
            json.dump(data, output, indent=2, ensure_ascii=False)
        except BaseException:
            output.close()
            staged.unlink(missing_ok=True)
            raise
    try:
        shutil.copy2(path, backup)
        shutil.copymode(path, staged)
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)
    return f'OpenCode: added {OPENCODE_PROVIDER}/{model_id} (backup {backup.name})'
