"""Per-frontend conversation-compaction settings.

Every chat frontend the manager installs trims conversation history its own
way, and none of them expose it in the dashboard. This module reads (and
optionally writes) each frontend's compaction knobs so one control on the
service card can rule them all:

  hermes     config.yaml per profile   compression.{enabled,threshold,
             threshold_tokens,target_ratio}
  vcc        same file (plugin)        context.engine + context.vcc.*
             (idle_compaction, cold_cache_prune, budget_ratio...)
  aider      ~/.aider.conf.yml         max_chat_history_tokens
  codex      ~/.codex/config.toml      model_context_window / auto compact
  opencode   opencode.json             compaction.*
  openhands  config.toml               condenser
  openclaw   openclaw.json             context/compaction

Hermes is edited exclusively through `hermes config set/unset` (with
HERMES_HOME pinned to the profile — the same discipline install_vcc.sh uses)
so the heavily-commented config.yaml survives the round-trip and unknown keys
aren't invented. Token counters (compression.threshold_tokens) are UNSET by
default: an absolute token counter silently overrides the ratio threshold,
which is the usual cause of "why did it compact at 73%?" surprises.

Non-Hermes frontends are edited in their own config files (JSON/YAML/TOML)
with surgical line/section edits; a .bak is written next to the file first.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

from traincenter import security as _sec

HERMES_ROOT = Path(os.path.expanduser('~/.hermes'))
HERMES_BIN = os.environ.get('HERMES_BIN') or str(HERMES_ROOT / 'hermes-agent' / '.hermes' / 'bin' / 'hermes')


def _safe_profile(profile):
    """Bound a request-supplied Hermes profile name before it picks a config
    path or HERMES_HOME (CodeQL py/path-injection on config.yaml reads):
    token allow-list (no '/' and no '..' — a token starts alnum), plus
    containment of the profile dir under ~/.hermes. Raises UnsafeValue;
    routes turn that into a 400 with the field named. Empty/'default'
    normalizes to 'default' (the shared ~/.hermes home)."""
    s = str(profile or '').strip()
    if not s or s == 'default':
        return 'default'
    name = _sec.safe_token(s, 'profile')
    if not _sec.under_root(HERMES_ROOT / 'profiles' / name, HERMES_ROOT):
        raise _sec.UnsafeValue(f'invalid profile: {profile}')
    return name

# Where each external frontend keeps its config (presence = installed-ish).
# Key names/format for compaction are filled in per frontend as they get
# wired; the path alone is enough for the card to show a live "installed" dot.
FRONTEND_CONFIG_PATHS = {
    'aider': Path(os.path.expanduser('~/.aider.conf.yml')),
    'codex': Path(os.path.expanduser('~/.codex/config.toml')),
    'opencode': Path(os.path.expanduser('~/.config/opencode/opencode.json')),
    'openhands': Path(os.path.expanduser('~/.openhands/config.toml')),
    'openclaw': Path(os.path.expanduser('~/.openclaw/openclaw.json')),
}


def frontend_present(slug):
    p = FRONTEND_CONFIG_PATHS.get(slug)
    return bool(p and p.exists())


def hermes_profiles():
    """Profile names: 'default' plus every dir under ~/.hermes/profiles."""
    out = ['default']
    pdir = HERMES_ROOT / 'profiles'
    if pdir.is_dir():
        out += sorted(p.name for p in pdir.iterdir() if p.is_dir())
    return out


def _hermes_env(profile):
    env = dict(os.environ)
    if profile and profile != 'default':
        env['HERMES_HOME'] = str(HERMES_ROOT / 'profiles' / profile)
    else:
        env.pop('HERMES_HOME', None)
    return env


def _hermes_config(profile, key):
    """Resolved value of a config key for one profile ('' when unset).
    CLI-backed and slow (~2-3 s per call: full CLI boot) — use _hermes_yaml
    for reads; this remains for one-off/validated checks."""
    try:
        r = subprocess.run([HERMES_BIN, 'config', 'get', key], env=_hermes_env(profile),
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return None
        v = r.stdout.strip()
        return v if v else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _hermes_set(profile, key, value):
    r = subprocess.run([HERMES_BIN, 'config', 'set', key, str(value)],
                       env=_hermes_env(profile), capture_output=True, text=True, timeout=60)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def _hermes_unset(profile, key):
    r = subprocess.run([HERMES_BIN, 'config', 'unset', key],
                       env=_hermes_env(profile), capture_output=True, text=True, timeout=60)
    return r.returncode == 0, (r.stderr or r.stdout).strip()


def _as_bool(s):
    return str(s).strip().lower() in ('true', '1', 'yes', 'on')


def _hermes_yaml(profile):
    """Parsed config.yaml for one profile's home; {} on any error.

    Reads must not go through `hermes config get`: every call pays the full
    CLI startup (~2-3 s) and the compaction card needed seven of them
    (~10 s to populate). Writes still use the CLI for validated edits.
    """
    home = (HERMES_ROOT / 'profiles' / profile) if profile and profile != 'default' else HERMES_ROOT
    try:
        import yaml
        with open(home / 'config.yaml', encoding='utf-8') as fh:
            data = yaml.safe_load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _yaml_walk(data, dotted):
    """Follow 'a.b.c' through nested dicts; None when any part is absent."""
    cur = data
    for part in dotted.split('.'):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _is_unset(v):
    """`hermes config get` prints 'null'/'None'/'' for absent keys."""
    return v is None or str(v).strip().lower() in ('', 'null', 'none')


def hermes_get(profile='default'):
    """Current Hermes compaction state for one profile (reads config.yaml)."""
    profile = _safe_profile(profile)  # route-supplied name: bound before use
    data = _hermes_yaml(profile)
    th = _yaml_walk(data, 'compression.threshold')
    en = _yaml_walk(data, 'compression.enabled')
    tt = _yaml_walk(data, 'compression.threshold_tokens')
    try:
        threshold = float(th)
    except (TypeError, ValueError):
        threshold = 0.50
    tokens = None
    if not _is_unset(tt):
        try:
            tokens = int(float(str(tt).strip()))
        except ValueError:
            tokens = None
    return {
        'threshold': threshold,
        'enabled': True if en is None else _as_bool(en),
        'threshold_tokens': tokens,
        'default_threshold': 0.50,
    }


def hermes_set(profile='default', threshold=None, enabled=None, null_token_counters=True):
    """Apply compaction prefs to one Hermes profile. threshold is a ratio
    (0.3..0.95) or None to leave alone; enabled True/False/None;
    null_token_counters=True removes compression.threshold_tokens /
    threshold_tokens_cap so only the ratio governs."""
    profile = _safe_profile(profile)  # route-supplied name: bound before use
    errs = []
    if threshold is not None:
        t = max(0.3, min(0.95, float(threshold)))
        ok, err = _hermes_set(profile, 'compression.threshold', t)
        if not ok:
            errs.append(f'threshold: {err}')
    if enabled is not None:
        ok, err = _hermes_set(profile, 'compression.enabled', 'true' if enabled else 'false')
        if not ok:
            errs.append(f'enabled: {err}')
    if null_token_counters:
        for key in ('compression.threshold_tokens', 'compression.threshold_tokens_cap'):
            _hermes_unset(profile, key)  # absent is fine; unset is best-effort
    return {'success': not errs, 'errors': errs}


def vcc_get(profile='default'):
    """VCC engine state: is it the active context engine + its knobs (reads config.yaml)."""
    profile = _safe_profile(profile)  # route-supplied name: bound before use
    data = _hermes_yaml(profile)
    engine = _yaml_walk(data, 'context.engine') or 'compressor'
    idle = _yaml_walk(data, 'context.vcc.idle_compaction')
    prune = _yaml_walk(data, 'context.vcc.cold_cache_prune')
    ratio = _yaml_walk(data, 'context.vcc.budget_ratio')
    return {
        'engine': str(engine),
        'active': str(engine) == 'vcc',
        'idle_compaction': _as_bool(idle) if not _is_unset(idle) else False,
        'cold_cache_prune': _as_bool(prune) if not _is_unset(prune) else False,
        'budget_ratio': float(ratio) if not _is_unset(ratio) else 0.06,
    }


def vcc_set(profile='default', active=None, idle_compaction=None, cold_cache_prune=None):
    profile = _safe_profile(profile)  # route-supplied name: bound before use
    errs = []
    if active is not None:
        ok, err = _hermes_set(profile, 'context.engine', 'vcc' if active else 'compressor')
        if not ok:
            errs.append(f'engine: {err}')
    if idle_compaction is not None:
        ok, err = _hermes_set(profile, 'context.vcc.idle_compaction',
                              'true' if idle_compaction else 'false')
        if not ok:
            errs.append(f'idle_compaction: {err}')
    if cold_cache_prune is not None:
        ok, err = _hermes_set(profile, 'context.vcc.cold_cache_prune',
                              'true' if cold_cache_prune else 'false')
        if not ok:
            errs.append(f'cold_cache_prune: {err}')
    return {'success': not errs, 'errors': errs}


# --- External frontends (verified against official docs, 2026-12) -----------
# aider   .aider.conf.yml   max-chat-history-tokens: soft token limit before
#                           chat history is summarized (defaults to the model's).
# codex   config.toml       model_context_window + model_auto_compact_token_limit
#                           (limit >90% of the window is silently ignored by Codex
#                           itself — we clamp), scope 'total'.
# openclaw openclaw.json    agents.defaults.compaction.enabled (+keepRecentTokens);
#                           OpenClaw's trigger is fixed (85% of window or
#                           window-reserve), so only enable/disable is exposed.
# opencode / openhands keep their chips on 'coming soon' until verified.

import re


def _backup(path):
    if path.exists():
        shutil.copy2(path, str(path) + '.bak-manager')


def _replace_or_insert(lines, pattern, newline, anchor=None):
    """Swap the first line matching `pattern`; otherwise insert `newline`
    before the first line matching `anchor` (or append). Comment-preserving."""
    for i, ln in enumerate(lines):
        if re.match(pattern, ln):
            lines[i] = newline
            return lines
    if anchor:
        for i, ln in enumerate(lines):
            if re.match(anchor, ln):
                lines.insert(i, newline)
                return lines
    lines.append(newline)
    return lines


def aider_get():
    p = FRONTEND_CONFIG_PATHS['aider']
    if not p.exists():
        return {'present': False, 'supported': True}
    m = re.search(r'^max-chat-history-tokens:\s*(\d+)', p.read_text(), re.M)
    return {'present': True, 'supported': True,
            'max_chat_history_tokens': int(m.group(1)) if m else None}


def aider_set(data):
    p = FRONTEND_CONFIG_PATHS['aider']
    tokens = data.get('aider_tokens')
    if tokens is None:
        ctx = int(data.get('context_length') or 131072)
        th = data.get('threshold')
        tokens = 0 if data.get('enabled') is False else int(ctx * (th if th is not None else 0.9))
    _backup(p)
    lines = p.read_text().splitlines() if p.exists() else []
    lines = _replace_or_insert(lines, r'^max-chat-history-tokens:',
                               f'max-chat-history-tokens: {int(tokens)}')
    p.write_text('\n'.join(lines) + '\n')
    return {'success': True, 'errors': [], 'aider_tokens': int(tokens)}


def _insert_in_section(lines, header, newline):
    """Insert `newline` at the end of the TOML table `header` unless the key
    is already there."""
    try:
        i = next(k for k, ln in enumerate(lines) if ln.strip() == header)
    except StopIteration:
        return lines
    key = newline.split('=', 1)[0].strip()
    j = next((k for k in range(i + 1, len(lines)) if lines[k].strip().startswith('[')), len(lines))
    if any(ln.strip().startswith(key + ' =') or ln.strip().startswith(key + '=') for ln in lines[i + 1:j]):
        return lines
    while j > i + 1 and not lines[j - 1].strip():
        j -= 1
    lines.insert(j, newline)
    return lines


def codex_get():
    p = FRONTEND_CONFIG_PATHS['codex']
    if not p.exists():
        return {'present': False, 'supported': True}
    txt = p.read_text()
    w = re.search(r'^model_context_window\s*=\s*(\d+)', txt, re.M)
    l = re.search(r'^model_auto_compact_token_limit\s*=\s*(\d+)', txt, re.M)
    return {'present': True, 'supported': True,
            'context_window': int(w.group(1)) if w else None,
            'auto_compact_limit': int(l.group(1)) if l else None}


def codex_set(data):
    p = FRONTEND_CONFIG_PATHS['codex']
    ctx = int(data.get('context_length') or 131072)
    th = data.get('threshold') if data.get('threshold') is not None else 0.9
    # Codex silently ignores limits above 90% of the window — clamp to its rule.
    limit = 0 if data.get('enabled') is False else min(int(ctx * th), int(ctx * 0.9))
    _backup(p)
    lines = p.read_text().splitlines() if p.exists() else []
    lines = _replace_or_insert(lines, r'^model_context_window\s*=',
                               f'model_context_window = {ctx}', anchor=r'^\[')
    lines = _replace_or_insert(lines, r'^model_auto_compact_token_limit\s*=',
                               f'model_auto_compact_token_limit = {limit}', anchor=r'^\[')
    lines = _replace_or_insert(lines, r'^model_auto_compact_token_limit_scope\s*=',
                               'model_auto_compact_token_limit_scope = "total"', anchor=r'^\[')
    # Backfill for connect blocks written before the capability existed:
    # local engines can't do Responses-API remote compaction.
    lines = _insert_in_section(lines, '[model_providers.llm-manager]',
                               'capabilities = { remote_compaction = "unsupported" }')
    p.write_text('\n'.join(lines) + '\n')
    return {'success': True, 'errors': [], 'auto_compact_limit': limit}


# opencode (SST): top-level "compaction" object in opencode.json(c) —
# auto (bool), buffer ("10%" = compact ~10% before the window fills;
# default "15%"), keep.tokens (default 15000). Docs: opencode.ai/docs/config.
def opencode_get():
    p = FRONTEND_CONFIG_PATHS['opencode']
    for path in (p, Path(str(p) + 'c')):
        if path.exists():
            try:
                cfg = json.loads(path.read_text())
            except (OSError, ValueError):
                return {'present': True, 'supported': True,
                        'error': 'config unreadable (JSONC comments? edit manually)'}
            comp = cfg.get('compaction') or {}
            return {'present': True, 'supported': True,
                    'enabled': comp.get('auto', True),
                    'buffer': comp.get('buffer', '15%'),
                    'keep_recent_tokens': (comp.get('keep') or {}).get('tokens', 15000)}
    return {'present': False, 'supported': True}


def opencode_set(data):
    p = FRONTEND_CONFIG_PATHS['opencode']
    if not p.exists() and Path(str(p) + 'c').exists():
        p = Path(str(p) + 'c')  # write back into whichever flavor exists
    try:
        cfg = json.loads(p.read_text()) if p.exists() else {}
    except (OSError, ValueError) as e:
        return {'success': False, 'errors': [f'cannot parse config: {e}']}
    if p.exists():
        _backup(p)
    comp = cfg.setdefault('compaction', {})
    if data.get('enabled') is not None:
        comp['auto'] = bool(data['enabled'])
    th = data.get('threshold')
    if th is not None and data.get('enabled') is not False:
        comp['buffer'] = f"{max(1, min(99, round(100 - float(th) * 100)))}%"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg, indent=2) + '\n')
    return {'success': True, 'errors': [], 'buffer': comp.get('buffer')}


def openclaw_get():
    p = FRONTEND_CONFIG_PATHS['openclaw']
    if not p.exists():
        return {'present': False, 'supported': True}
    try:
        cfg = json.loads(p.read_text())
    except (OSError, ValueError):
        return {'present': True, 'supported': True, 'error': 'config unreadable'}
    comp = ((cfg.get('agents') or {}).get('defaults') or {}).get('compaction') or {}
    return {'present': True, 'supported': True,
            'enabled': comp.get('enabled', True),
            'keep_recent_tokens': comp.get('keepRecentTokens', 20000),
            'note': 'trigger fixed at 85% of window (or window-reserve)'}


def openclaw_set(data):
    p = FRONTEND_CONFIG_PATHS['openclaw']
    if not p.exists():
        return {'success': False, 'errors': ['openclaw.json not found']}
    try:
        cfg = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        return {'success': False, 'errors': [f'cannot parse config: {e}']}
    _backup(p)
    agents = cfg.setdefault('agents', {})
    defaults = agents.setdefault('defaults', {})
    comp = defaults.setdefault('compaction', {})
    if data.get('enabled') is not None:
        comp['enabled'] = bool(data['enabled'])
    comp.setdefault('keepRecentTokens', 20000)
    p.write_text(json.dumps(cfg, indent=2) + '\n')
    return {'success': True, 'errors': []}
