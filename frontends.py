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

HERMES_ROOT = Path(os.path.expanduser('~/.hermes'))
HERMES_BIN = os.environ.get('HERMES_BIN') or str(HERMES_ROOT / 'hermes-agent' / '.hermes' / 'bin' / 'hermes')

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
    """Resolved value of a config key for one profile ('' when unset)."""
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


def _is_unset(v):
    """`hermes config get` prints 'null'/'None'/'' for absent keys."""
    return v is None or str(v).strip().lower() in ('', 'null', 'none')


def hermes_get(profile='default'):
    """Current Hermes compaction state for one profile."""
    th = _hermes_config(profile, 'compression.threshold')
    en = _hermes_config(profile, 'compression.enabled')
    tt = _hermes_config(profile, 'compression.threshold_tokens')
    return {
        'threshold': float(th) if not _is_unset(th) else 0.50,
        'enabled': _as_bool(en) if not _is_unset(en) else True,
        'threshold_tokens': int(tt) if not _is_unset(tt) else None,
        'default_threshold': 0.50,
    }


def hermes_set(profile='default', threshold=None, enabled=None, null_token_counters=True):
    """Apply compaction prefs to one Hermes profile. threshold is a ratio
    (0.3..0.95) or None to leave alone; enabled True/False/None;
    null_token_counters=True removes compression.threshold_tokens /
    threshold_tokens_cap so only the ratio governs."""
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
    """VCC engine state: is it the active context engine + its knobs."""
    engine = _hermes_config(profile, 'context.engine') or 'compressor'
    idle = _hermes_config(profile, 'context.vcc.idle_compaction')
    prune = _hermes_config(profile, 'context.vcc.cold_cache_prune')
    ratio = _hermes_config(profile, 'context.vcc.budget_ratio')
    return {
        'engine': engine,
        'active': engine == 'vcc',
        'idle_compaction': _as_bool(idle) if not _is_unset(idle) else False,
        'cold_cache_prune': _as_bool(prune) if not _is_unset(prune) else False,
        'budget_ratio': float(ratio) if not _is_unset(ratio) else 0.06,
    }


def vcc_set(profile='default', active=None, idle_compaction=None, cold_cache_prune=None):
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
