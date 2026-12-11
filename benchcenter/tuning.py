"""Staged, bounded configuration search (pure planning logic; the runner
executes it). Never a full Cartesian product:

A baseline · B feasibility (startup + smoke request, inside every evaluation)
C one parameter at a time · D pairwise combinations of promising values
E long-context · F concurrency · G quality + stability on finalists
H repeated confirmation of the best against the baseline.
"""
import itertools

from . import recommend
from .schema import config_hash, new_config

PHASES = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H']
PHASE_LABELS = {'A': 'Baseline', 'B': 'Feasibility', 'C': 'Individual parameters', 'D': 'Combinations',
                'E': 'Long-context validation', 'F': 'Concurrency validation',
                'G': 'Quality & stability', 'H': 'Final confirmation'}


def _norm(v):
    return sorted(v) if isinstance(v, list) else v


def individual(baseline, params, max_configs):
    """One-at-a-time variations of the baseline, at most max_configs."""
    out = []
    seen = {config_hash(baseline)}
    for p in params:
        for v in p.get('tune_values') or []:
            if _norm(v) == _norm(baseline.get(p['id'])):
                continue
            cand = dict(baseline)
            cand[p['id']] = v
            h = config_hash(cand)
            if h in seen:
                continue
            seen.add(h)
            out.append(new_config(cand, f'{p["id"]}={_label(v)}', phase='C'))
            if len(out) >= max_configs:
                return out
    return out


def _label(v):
    return '+'.join(map(str, v)) if isinstance(v, list) else str(v)


def promising(baseline_cfg, screened, min_gain=3.0):
    """(param, value) pairs whose single change measured better than the
    baseline on decode, prefill or memory headroom, without failing."""
    b = baseline_cfg.get('summary') or {}
    out = []
    for c in screened:
        if c.get('status') != 'validated':
            continue
        s = c.get('summary') or {}
        changed = [k for k in c['params'] if _norm(c['params'][k]) != _norm(baseline_cfg['params'].get(k))]
        if len(changed) != 1:
            continue
        gains = []
        for key in ('decode_tps', 'prefill_tps', 'min_vram_avail_mb', 'min_ram_avail_mb'):
            if s.get(key) is not None and b.get(key):
                gains.append((s[key] - b[key]) / abs(b[key]) * 100)
        t = s.get('ttft_ms'), b.get('ttft_ms')
        if t[0] is not None and t[1]:
            gains.append((t[1] - t[0]) / t[1] * 100)
        if gains and max(gains) >= min_gain:
            k = changed[0]
            out.append((k, c['params'][k], max(gains)))
    out.sort(key=lambda t: -t[2])
    return out


def combinations(baseline, prom, max_configs, tried_ids=()):
    """Pairwise combinations across different parameters, then one
    'all promising values' candidate."""
    out = []
    seen = set(tried_ids) | {config_hash(baseline)}
    best_per_param = {}
    for k, v, g in prom:
        best_per_param.setdefault(k, (v, g))
    for (k1, v1, _), (k2, v2, _) in itertools.combinations(prom, 2):
        if k1 == k2:
            continue
        cand = dict(baseline)
        cand[k1] = v1
        cand[k2] = v2
        h = config_hash(cand)
        if h in seen:
            continue
        seen.add(h)
        out.append(new_config(cand, f'{k1}={_label(v1)} + {k2}={_label(v2)}', phase='D'))
        if len(out) >= max_configs:
            return out
    if len(best_per_param) > 2:
        cand = dict(baseline)
        for k, (v, _) in best_per_param.items():
            cand[k] = v
        h = config_hash(cand)
        if h not in seen and len(out) < max_configs:
            out.append(new_config(cand, 'all promising: ' + ', '.join(f'{k}={_label(v)}' for k, (v, _) in best_per_param.items()),
                                  phase='D'))
    return out


def finalists(configs, profile='coding_agent', n=3, req=None):
    """Best validated candidates by profile score (baseline always kept for comparison)."""
    base = next((c for c in configs if c.get('origin') == 'baseline'), None)
    valid = [c for c in configs if c.get('origin') != 'baseline' and not recommend.constraints(
        c, base, {**recommend.DEFAULT_REQ, **(req or {})})]
    sc = recommend.score(valid, recommend.PROFILES.get(profile, recommend.PROFILES['coding_agent'])['weights'])
    valid.sort(key=lambda c: -sc[c['id']][0])
    return valid[:n]


def should_stop(elapsed, budget_s, evaluated, max_configs):
    if budget_s and elapsed >= budget_s:
        return 'time budget reached'
    if max_configs and evaluated >= max_configs:
        return 'configuration budget reached'
    return None


def reuse_prior(prior_configs, wanted_id, compat):
    """A compatible earlier measurement of the same parameter set, labeled
    as prior evidence (used for ordering/pruning, never recommended
    without re-validation)."""
    for c in prior_configs:
        if c.get('id') == wanted_id and compat:
            out = dict(c)
            out['evidence'] = 'prior_run'
            out['status'] = 'outdated'
            return out
    return None
