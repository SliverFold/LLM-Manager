"""Backend capability adapters.

An adapter knows, for one kind of target, which runtime parameters exist,
how to read and persist them through the manager's existing storage, and
which values auto-tuning may try. Parameters are only offered for tuning
when the installed engine's own --help lists the flag ('verified'); a
parameter the manager already uses but the help could not confirm is
'documented' (editable, never auto-tuned). Nothing here starts or stops an
engine: the api layer does that through the manager's own endpoints.
"""
import json
import os
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Param:
    id: str
    name: str
    description: str
    type: str                     # 'int' | 'select' | 'multi'
    values: list = None           # allowed values (select/multi)
    min: int = None
    max: int = None
    default: object = None        # engine default (None = unknown / not set)
    restart_required: bool = True
    hardware: dict = None         # constraints, e.g. {'vendor': ['nvidia']}
    backend_versions: str = None  # e.g. '>=0.7' when known; None = any detected version
    model_constraints: str = None
    depends_on: list = field(default_factory=list)
    excludes: list = field(default_factory=list)
    impact: str = ''              # 'memory', 'speed', 'context', 'concurrency', 'quality'
    tune_values: list = None      # candidates auto-tuning may try
    verified: object = None       # True (in --help), False (missing), None (could not check)
    source: str = ''

    def to_dict(self):
        return asdict(self)


def _help_text(cmds, cache_key):
    """Run the first working `--help` command; cached by executable mtime."""
    cache = Path(os.environ.get('BENCHCENTER_DIR') or (Path.home() / 'logs' / 'benchcenter')) / 'help-cache.json'
    try:
        data = json.loads(cache.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        data = {}
    if cache_key in data:
        return data[cache_key]
    text = None
    for cmd in cmds:
        try:
            kw = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {}
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=20, **kw)
            t = (r.stdout or '') + (r.stderr or '')
            if '--' in t:
                text = t
                break
        except (OSError, subprocess.SubprocessError):
            continue
    if text is not None:
        data[cache_key] = text
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data), encoding='utf-8')
        except OSError:
            pass
    return text


def _version(cmd):
    try:
        kw = {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)} if os.name == 'nt' else {}
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, **kw)
        t = ((r.stdout or '') + (r.stderr or '')).strip()
        m = re.search(r'v?(\d+\.\d+(?:\.\d+)?(?:[-+.\w]*)?)', t)
        b = re.search(r'(?:build|commit)[:\s]+([0-9a-f]{6,40}|\d+)', t, re.I)
        return {'version': m.group(1) if m else (t.splitlines()[0][:60] if t else None),
                'build': b.group(1) if b else None}
    except (OSError, subprocess.SubprocessError):
        return {'version': None, 'build': None}


def flag_in_help(help_text, flag):
    if help_text is None:
        return None
    return re.search(r'(^|[\s,\[])' + re.escape(flag) + r'(?=[\s,=\]<]|$)', help_text, re.M) is not None


class Adapter:
    backend = 'generic'
    name = 'OpenAI-compatible (passive)'

    def __init__(self, ctx):
        self.ctx = ctx  # dict: services, save_services, installer, basalt_tools

    def info(self, target):
        return {'version': None, 'build': None}

    def capabilities(self, target):
        return []

    def current(self, target):
        return {}

    def validate(self, target, params):
        caps = {p.id: p for p in self.capabilities(target)}
        clean = {}
        for k, v in (params or {}).items():
            p = caps.get(k)
            if p is None:
                return None, f'{k}: not a parameter of {self.name}'
            if v is None or v == '' or v == []:
                clean[k] = None
                continue
            if p.type == 'int':
                try:
                    n = int(v)
                except (TypeError, ValueError):
                    return None, f'{k}: not a number'
                if (p.min is not None and n < p.min) or (p.max is not None and n > p.max):
                    return None, f'{k}: must be {p.min}..{p.max}'
                clean[k] = n
            elif p.type == 'select':
                if str(v) not in [str(x) for x in p.values or []]:
                    return None, f'{k}: one of {", ".join(map(str, p.values or []))}'
                clean[k] = str(v)
            elif p.type == 'multi':
                vals = v if isinstance(v, list) else [v]
                bad = [x for x in vals if x not in (p.values or [])]
                if bad:
                    return None, f'{k}: unknown values {bad}'
                clean[k] = list(vals)
        for k in clean:
            for ex in caps[k].excludes:
                if clean.get(k) and clean.get(ex):
                    return None, f'{k} and {ex} cannot be combined'
        return clean, None

    def write(self, target, params):
        raise NotImplementedError('this backend has no writable configuration')

    def supports_restart(self, target):
        return False

    def tunable(self, target):
        return [p for p in self.capabilities(target) if p.verified is True and p.tune_values]


# ---------------------------------------------------------------- Basalt

class BasaltAdapter(Adapter):
    backend = 'basalt'
    name = 'Basalt'

    def _bt(self):
        return self.ctx['basalt_tools']

    def _exe(self, target):
        d = Path(target['dir'])
        for c in (d / 'basalt.exe', d / 'bin' / 'basalt.exe', d / 'basalt', d / 'bin' / 'basalt'):
            if c.exists():
                return c
        return None

    def info(self, target):
        exe = self._exe(target)
        return _version([str(exe), '--version']) if exe else {'version': None, 'build': None}

    def _help(self, target):
        exe = self._exe(target)
        if not exe:
            return None
        try:
            key = f'basalt|{exe}|{int(exe.stat().st_mtime)}'
        except OSError:
            return None
        return _help_text([[str(exe), 'serve', '--help'], [str(exe), '--help']], key)

    def capabilities(self, target):
        import psutil
        help_t = self._help(target)
        cores = psutil.cpu_count(logical=False) or psutil.cpu_count() or 4
        tune = {
            'kv': None,  # filled from the schema options
            'spec': [0, 2, 4, 8],
            'pool-workers': sorted({max(1, cores // 2), cores, min(256, cores * 2)}),
            'max-running': [1, 2, 4],
            'ple-io': ['direct', 'ram'],
            'drafter': None,
        }
        impact = {'kv': 'memory', 'max-context': 'context', 'spec': 'speed', 'drafter': 'speed',
                  'pool-workers': 'speed', 'ram-reserve-mib': 'memory', 'vram-reserve-mib': 'memory',
                  'max-running': 'concurrency', 'ple-io': 'memory', 'grammar': 'quality', 'vision': 'memory'}
        out = []
        for o in self._bt().OPTION_SCHEMA:
            k = o['key']
            ver = flag_in_help(help_t, f'--{k}')
            tv = tune.get(k, None)
            if k in tune and tv is None and o['type'] == 'select':
                tv = list(o['options'])
            out.append(Param(
                id=k, name=k, description=o.get('help', ''), type=o['type'],
                values=o.get('options'), min=o.get('min'), max=o.get('max'),
                restart_required=True, impact=impact.get(k, ''),
                depends_on=['spec'] if k == 'drafter' else [],
                tune_values=tv, verified=ver,
                source='basalt --help' if ver else ('manager schema (help unavailable)' if ver is None else 'manager schema; not in this build\'s --help'),
            ))
        return out

    def current(self, target):
        return self._bt().load_options(target['dir'], target['pack_name'])

    def write(self, target, params):
        merged = {k: v for k, v in self.current(target).items()}
        for k, v in params.items():
            if v is None:
                merged.pop(k, None)
            else:
                merged[k] = v
        saved, err = self._bt().save_options(target['dir'], target['pack_name'], merged)
        if err:
            raise ValueError(err)
        return saved

    def supports_restart(self, target):
        return True

    def configured_ctx(self, target, params=None):
        p = params if params is not None else self.current(target)
        return int(p.get('max-context') or 8192)


# ---------------------------------------------------------------- llama.cpp

LLAMA_KV = ['f16', 'bf16', 'q8_0', 'q5_0', 'q4_0', 'q5_1', 'q4_1']


class LlamaCppAdapter(Adapter):
    backend = 'llama_cpp'
    name = 'llama.cpp'

    def _svc(self, target):
        return self.ctx['services'].get(target['service_key']) or {}

    def _binary(self):
        import shutil
        for c in (shutil.which('llama-server'), os.path.expanduser('~/llama.cpp/build/bin/llama-server'),
                  os.path.expanduser('~/llama.cpp/install/bin/llama-server')):
            if c and os.path.exists(c):
                return c
        return None

    def info(self, target):
        b = self._binary()
        return _version([b, '--version']) if b else {'version': None, 'build': None}

    def capabilities(self, target):
        from loaders.llama_cpp import LlamaCppLoader
        b = self._binary()
        help_t = None
        if b:
            try:
                help_t = _help_text([[b, '--help']], f'llama|{b}|{int(os.path.getmtime(b))}')
            except OSError:
                help_t = None
        vendor = target.get('gpu_vendor')
        presets = [p for p in LlamaCppLoader.perf_presets
                   if p['id'] != 'default' and (not p.get('vendors') or not vendor or vendor in p['vendors'])]

        def preset_ok(p):
            if help_t is None:
                return None
            flags = [a.split()[0] for a in p.get('args') or []]
            return all(flag_in_help(help_t, f) for f in flags) if flags else True

        verified_presets = [p['id'] for p in presets if preset_ok(p)]
        ctx_ok = flag_in_help(help_t, '--ctx-size') or flag_in_help(help_t, '-c')
        kv_ok = flag_in_help(help_t, '--cache-type-k')
        return [
            Param(id='max_model_len', name='Context size', description='-c: context window in tokens',
                  type='int', min=512, max=4194304, impact='context', verified=ctx_ok,
                  tune_values=None, source='llama-server --help' if ctx_ok else 'manager loader'),
            Param(id='kv_cache_type', name='KV cache type', description='--cache-type-k/v quantization',
                  type='select', values=LLAMA_KV, default='f16', impact='memory', verified=kv_ok,
                  tune_values=['f16', 'q8_0', 'q4_0'], source='llama-server --help' if kv_ok else 'manager loader'),
            Param(id='perf_preset', name='Performance presets', description='Manager perf arms (flags/env), combinable',
                  type='multi', values=[p['id'] for p in presets], impact='speed',
                  verified=True if (help_t is not None and verified_presets) else (None if help_t is None else False),
                  tune_values=[[pid] for pid in verified_presets if pid not in ('metrics', 'check-tensors', 'cpu-only')],
                  source='manager presets checked against llama-server --help'),
        ]

    def current(self, target):
        dp = self._svc(target).get('default_params') or {}
        pp = dp.get('perf_preset')
        pp = pp if isinstance(pp, list) else ([] if not pp or pp == 'default' else [pp])
        return {'max_model_len': dp.get('max_model_len') or dp.get('context_length'),
                'kv_cache_type': dp.get('kv_cache_type') or 'f16', 'perf_preset': pp}

    def write(self, target, params):
        svc = self.ctx['services'].get(target['service_key'])
        if svc is None:
            raise ValueError('service no longer exists')
        dp = dict(svc.get('default_params') or {})
        for k, v in params.items():
            if v is None:
                dp.pop(k, None)
            else:
                dp[k] = v
        svc['default_params'] = dp
        self.ctx['save_services']()
        return self.current(target)

    def supports_restart(self, target):
        return True

    def configured_ctx(self, target, params=None):
        p = params if params is not None else self.current(target)
        try:
            return int(p.get('max_model_len') or 0) or None
        except (TypeError, ValueError):
            return None


class PassiveAdapter(Adapter):
    """Any other OpenAI-compatible service: benchmark only."""

    def __init__(self, ctx, loader=None):
        super().__init__(ctx)
        self.loader = loader
        if loader:
            self.name = f'{loader} (passive)'

    def configured_ctx(self, target, params=None):
        return target.get('max_ctx')


def for_target(target, ctx):
    b = target.get('backend')
    if b == 'basalt':
        return BasaltAdapter(ctx)
    if b == 'llama_cpp':
        return LlamaCppAdapter(ctx)
    return PassiveAdapter(ctx, b)


def diff(caps, current, proposed):
    """Rows for the preview table; unrelated parameters are never touched."""
    names = {p.id: p for p in caps}
    rows = []
    for k, v in proposed.items():
        cur = current.get(k)
        p = names.get(k)
        rows.append({'param': k, 'name': p.name if p else k, 'current': cur, 'new': v,
                     'changed': _norm(cur) != _norm(v),
                     'restart_required': bool(p.restart_required) if p else True})
    return rows


def _norm(v):
    if v in (None, '', []):
        return None
    if isinstance(v, list):
        return sorted(map(str, v))
    return str(v)
