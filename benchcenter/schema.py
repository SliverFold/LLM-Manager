"""The benchmark run record: one JSON document per run.

Every number that was not measured stays None (shown as "unavailable"),
every estimated number carries a `*_source` of 'estimated', and nothing that
looks like a credential is ever stored.
"""
import hashlib
import json
import re
import time
import uuid

from . import SCHEMA_VERSION, SUITE_VERSION

RUN_STATUSES = ('queued', 'running', 'done', 'failed', 'cancelled', 'interrupted')
CONFIG_STATUSES = ('pending', 'running', 'validated', 'failed', 'unsupported',
                   'skipped', 'unstable', 'estimated', 'outdated', 'rejected')

FAILURE_CLASSES = (
    'gpu_oom',             # the engine reported a GPU out-of-memory error
    'ram_exhausted',       # available system RAM fell under the safety floor or the OS killed it
    'backend_memory_guard',  # the engine refused the request/config to protect memory
    'startup_failed',      # model did not become ready
    'api_timeout',
    'process_crash',       # the engine process vanished mid-test
    'invalid_output',
    'unsupported_config',
    'safety_abort',        # our own threshold stopped it (temperature, swap, VRAM)
    'user_cancelled',
    'http_error',
    'connection_error',
)

_OOM = re.compile(r'out of memory|cuda.*oom|\boom\b|hipErrorOutOfMemory|cudaErrorMemoryAllocation|'
                  r'failed to allocate|insufficient (gpu )?memory', re.I)
_GUARD = re.compile(r'memory guard|exceeds (the )?(available|free) memory|not enough (free )?(v?ram|memory)|'
                    r'context (length|size).*(exceed|too large)|kv cache.*(full|exhaust)', re.I)


def classify_error(text, status=None):
    """Map an engine/HTTP error message to a FAILURE_CLASSES entry."""
    t = str(text or '')
    if _OOM.search(t):
        return 'gpu_oom' if re.search(r'cuda|gpu|vram|hip|device', t, re.I) else 'ram_exhausted'
    if _GUARD.search(t):
        return 'backend_memory_guard'
    if re.search(r'timed? ?out', t, re.I):
        return 'api_timeout'
    if re.search(r'connection (refused|reset|aborted)|remote end closed|no connection', t, re.I):
        return 'connection_error'
    if status:
        return 'http_error'
    return 'invalid_output'


# whole-key matches only: 'max_tokens' / 'prompt_tokens' are measurements, not secrets
_SECRET_KEY = re.compile(r'^(authorization|cookie|credentials?|passwd|key_file)$'
                         r'|(^|[_-])(api[_-]?key|apikey|token|secret|password)$', re.I)


def sanitize(obj):
    """Deep copy without credential-looking keys or bearer strings."""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if _SECRET_KEY.search(str(k)):
                continue
            out[k] = sanitize(v)
        return out
    if isinstance(obj, list):
        return [sanitize(v) for v in obj]
    if isinstance(obj, str) and re.match(r'(?i)bearer\s+\S+', obj):
        return 'Bearer ***'
    return obj


def config_hash(params):
    """Stable id of a parameter set (order-independent)."""
    blob = json.dumps(params or {}, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha1(blob.encode()).hexdigest()[:12]


def new_run(kind, preset, target, request, name=None):
    now = time.time()
    rid = time.strftime('%Y%m%d-%H%M%S', time.localtime(now)) + '-' + uuid.uuid4().hex[:6]
    return {
        'schema_version': SCHEMA_VERSION,
        'suite_version': SUITE_VERSION,
        'id': rid,
        'name': name or f'{preset} · {target.get("name") or target.get("id")}',
        'tags': [],
        'favorite': False,
        'kind': kind,                      # 'benchmark' | 'autotune'
        'preset': preset,
        'status': 'queued',
        'created': now,
        'started': None,
        'finished': None,
        'request': sanitize(request),
        'target': sanitize(target),
        'environment': None,
        'baseline_config': None,
        'configs': [],
        'memory_samples': [],
        'failures': [],
        'recommendations': [],
        'applied': [],
        'limitations': [],
        'seed': request.get('seed', 1234) if isinstance(request, dict) else 1234,
    }


def new_config(params, label, origin='candidate', phase=None, estimated=False):
    return {
        'id': config_hash(params),
        'label': label,
        'params': dict(params or {}),
        'origin': origin,                  # 'baseline' | 'candidate'
        'phase': phase,
        'status': 'estimated' if estimated else 'pending',
        'results': {},
        'summary': {},
        'failures': [],
        'repetitions': 0,
        'started': None,
        'finished': None,
    }


def add_failure(holder, cls, message, stage=None, extra=None):
    if cls not in FAILURE_CLASSES:
        cls = 'invalid_output'
    f = {'class': cls, 'message': str(message)[:500], 'stage': stage, 'ts': time.time()}
    if extra:
        f.update(sanitize(extra))
    holder.setdefault('failures', []).append(f)
    return f


def migrate(rec):
    """Upgrade an older record in memory (never rewrites the file on read)."""
    if not isinstance(rec, dict):
        return rec
    v = rec.get('schema_version') or 0
    if v < 1:
        rec.setdefault('tags', [])
        rec.setdefault('favorite', False)
        rec.setdefault('configs', [])
        rec.setdefault('failures', [])
        rec.setdefault('recommendations', [])
        rec.setdefault('applied', [])
        rec.setdefault('limitations', [])
        rec['schema_version'] = 1
    return rec


SUMMARY_KEYS = ('decode_tps', 'prefill_tps', 'ttft_ms', 'tpot_ms', 'e2e_ms', 'quality_score',
                'tool_call_validity', 'max_stable_ctx', 'max_generate_ctx', 'max_quality_ctx',
                'min_ram_avail_mb', 'min_vram_avail_mb', 'peak_vram_mb', 'peak_ram_used_mb',
                'best_concurrency', 'aggregate_tps_best', 'cache_ttft_gain_pct', 'error_rate',
                'stability_ok', 'energy_j_per_token')


def headline(rec):
    """Numbers for the history list: the baseline config's summary, else the first measured one."""
    cfgs = rec.get('configs') or []
    pick = next((c for c in cfgs if c.get('origin') == 'baseline' and c.get('summary')), None)
    pick = pick or next((c for c in cfgs if c.get('summary')), None)
    s = (pick or {}).get('summary') or {}
    return {k: s.get(k) for k in SUMMARY_KEYS}
