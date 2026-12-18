"""Flask blueprint /api/traincenter/* — REST surface for the Training card.

app.py calls init_app(app, ctx) with:
    ctx = {'installer': installer_module, 'gpu_info': get_gpu_info}
so this package never reaches into app.py globals.
"""
import os
import shutil
import time
from pathlib import Path

import platform_compat as pc

from flask import Blueprint, jsonify, request

from . import adapters, datasets, engines, hardware, presets, runs, security
from .paths import DATASETS, ensure_dirs

_bp = Blueprint('traincenter', __name__, url_prefix='/api/traincenter')
_ctx = {}


def init_app(app, ctx=None):
    global _ctx
    _ctx = ctx or {}
    ensure_dirs()
    app.register_blueprint(_bp)


def _installer():
    return _ctx.get('installer')


def _gpus():
    fn = _ctx.get('gpu_info')
    try:
        rows = fn() if fn else []
    except Exception:
        rows = []
    return [{'index': g.get('index'), 'name': g.get('name'), 'vendor': g.get('vendor'),
             'memory_total': g.get('memory_total'), 'memory_used': g.get('memory_used')}
            for g in rows]


# ----------------------------------------------------------------- status

@_bp.route('/status')
def status():
    engine = request.args.get('engine') or 'unsloth'
    if engine not in ('unsloth', 'llamafactory'):
        engine = 'unsloth'
    backend = engines.detect_engine(engine)
    hw = hardware.report(_gpus())
    return jsonify({'ok': True,
                    'engine': engine,
                    'engines': engines.detect_all(),
                    'backend': backend,
                    'studio': (engines.board_status() if engine == 'llamafactory'
                               else engines.studio_status()),
                    'gpus': _gpus(),
                    'hardware': hw,
                    'jobs': runs.list_jobs(),
                    'active_run': next((r for r in runs.list_runs()
                                        if r.get('status') in ('running', 'stopping')), None)})


@_bp.route('/hardware')
def hardware_report():
    return jsonify({'ok': True, **hardware.report(_gpus())})


# ------------------------------------------------------------ backend ops

@_bp.route('/backend/install', methods=['POST'])
def backend_install():
    inst = _installer()
    if not inst:
        return jsonify({'error': 'installer unavailable'}), 500
    kind = request.args.get('engine') or 'unsloth'
    body = request.get_json(silent=True) or {}
    kind = body.get('engine') or kind
    if kind not in ('unsloth', 'llamafactory'):
        return jsonify({'error': 'engine must be unsloth or llamafactory'}), 400
    params = {'dir': str(engines.LLAMAFACTORY_DIR if kind == 'llamafactory'
                          else engines.UNSLOTH_DIR)}
    if body.get('update'):
        job_id, err = inst.start_update_job(kind, params)
    else:
        job_id, err = inst.start_job(kind, params)
    if err:
        return jsonify({'error': err}), 400
    return jsonify({'success': True, 'job': job_id})


@_bp.route('/backend/uninstall', methods=['POST'])
def backend_uninstall():
    inst = _installer()
    if not inst:
        return jsonify({'error': 'installer unavailable'}), 500
    body = request.get_json(silent=True) or {}
    kind = body.get('engine') or 'unsloth'
    if kind not in ('unsloth', 'llamafactory'):
        return jsonify({'error': 'engine must be unsloth or llamafactory'}), 400
    if kind == 'llamafactory':
        engines.stop_board()
        job_id, err = inst.start_uninstall_job('llamafactory', {'dir': str(engines.LLAMAFACTORY_DIR)})
    else:
        engines.stop_studio()
        job_id, err = inst.start_uninstall_job('unsloth', {'dir': str(engines.UNSLOTH_DIR)})
    if err:
        return jsonify({'error': err}), 400
    return jsonify({'success': True, 'job': job_id})


@_bp.route('/studio', methods=['POST'])
def studio():
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    engine = body.get('engine') or 'unsloth'
    if engine == 'llamafactory':
        res = engines.start_board() if action == 'start' else (
            engines.stop_board() if action == 'stop' else {'error': 'action start|stop'})
    else:
        res = engines.start_studio() if action == 'start' else (
            engines.stop_studio() if action == 'stop' else {'error': 'action start|stop'})
    return jsonify(res)


@_bp.route('/studio/log')
def studio_log():
    # engine so the LLaMA Board tail is reachable too
    if request.args.get('engine') == 'llamafactory':
        return jsonify({'ok': True, 'log': engines.board_log_tail(
            int(request.args.get('lines', 120)))})
    return jsonify({'ok': True, 'log': engines.studio_log_tail(
        int(request.args.get('lines', 120)))})


# ---------------------------------------------------------------- models

_scan_t = 0.0
_scan_models = None
_HUB_RE = __import__('re').compile(r'^[\w.-]+/[\w.-]+$')
_PREQUANT_RE = __import__('re').compile(r'(awq|gptq|fp8|mxfp4|gguf|bnb|marlin|exl)', __import__('re').I)


def _prequantized_reason(d: Path, name: str):
    """QLoRA starts from FP weights and quantizes on load; a repo that is
    already AWQ/FP8/... can't be re-quantized — it can't be a training base."""
    try:
        cfg = d / 'config.json'
        if cfg.exists():
            import json as _json
            j = _json.loads(cfg.read_text(encoding='utf-8'))
            qc = j.get('quantization_config') or {}
            m = (qc.get('quant_method') or '').lower()
            if m:
                return f'pre-quantized ({m})'
    except (OSError, ValueError):
        pass
    mm = _PREQUANT_RE.search(name or '')
    if mm:
        return f'pre-quantized ({mm.group(1)})'
    return None


@_bp.route('/base_models')
def base_models():
    global _scan_t, _scan_models
    if _scan_models is not None and time.time() - _scan_t < 60:
        return jsonify({'ok': True, 'models': _scan_models})
    out = []
    try:
        from loaders.base import scan_all_model_dirs
        for m in scan_all_model_dirs():
            if m.get('format') not in ('weights', 'safetensors'):
                continue
            p = m.get('path') or ''
            d = Path(p)
            # hf_cache paths nest under snapshots/<rev>/, so search recursively
            if not p or not d.is_dir() or next(d.rglob('*.safetensors'), None) is None:
                continue
            size = m.get('size_gb') or 0.0
            if not size:
                total = 0
                try:
                    for f in d.rglob('*.safetensors'):
                        total += f.stat().st_size
                except OSError:
                    pass
                size = total / 1024 ** 3
            reason = _prequantized_reason(d, m.get('name') or d.name)
            out.append({'name': m.get('name') or d.name, 'path': p,
                        'size_gb': round(size, 2), 'source': m.get('source', ''),
                        'trainable': reason is None, 'reason': reason})
    except Exception as exc:  # scan must never 500 the card
        return jsonify({'ok': False, 'models': [], 'error': str(exc)})
    out.sort(key=lambda m: str(m['name']).lower())
    _scan_t, _scan_models = time.time(), out
    return jsonify({'ok': True, 'models': out})


@_bp.route('/presets')
def get_presets():
    return jsonify({'ok': True, 'presets': list(presets.PRESETS.values())})


def _local_model_dir(q):
    """Contain a request-supplied local model path: expanduser + resolve, then
    require it under the user's home. Every configured model root (hf_cache,
    gguf_dirs, extra/model_map dirs, LM Studio, ollama) lives there, so the
    honest contract 'a folder on this machine' still holds while /etc, /root,
    etc. are out. Drive-mount models (scan_drive_mounts) keep resolving via
    the scanned-list branch below. Never raises; None = not usable."""
    s = str(q or '')
    if not s or len(s) > 300 or '\x00' in s:
        return None
    try:
        rp = Path(os.path.expanduser(s)).resolve()
        home = Path.home().resolve()
    except (OSError, ValueError):
        return None
    if rp == home or not str(rp).startswith(str(home) + os.sep):
        return None
    return rp


def _resolve_model(q):
    d = _local_model_dir(q)
    if d is not None and d.is_dir():
        return {'name': d.name, 'path': str(d), 'size_gb': 0.0}
    for m in (_scan_models or []):
        if m['name'] == q or m['path'] == q:
            return m
    if q and _HUB_RE.match(q):  # HuggingFace repo id — unsloth downloads on demand
        return {'name': q, 'path': q, 'size_gb': 0.0, 'hub': True}
    return None


def _gpu_sel_list(sel):
    """Normalize a gpu/gpus selection into an ordered, unique list of index
    strings. Accepts None/'' (no selection), an int, '0,2', or a JSON list."""
    if sel is None or sel == '':
        return []
    parts = ([str(x).strip() for x in sel] if isinstance(sel, (list, tuple))
             else str(sel).split(','))
    out = []
    for p in parts:
        if p != '' and p not in out:
            out.append(p)
    return out


def _estimate_for(model_q, preset_id, gpu_sel, seq=None, batch=None):
    p = presets.preset(preset_id)
    m = _resolve_model(model_q)
    if not p or not m:
        return None
    size = m.get('size_gb') or 0.0
    if not size:
        total = 0
        try:
            for f in Path(m['path']).rglob('*.safetensors'):
                total += f.stat().st_size
        except OSError:
            pass
        size = total / 1024 ** 3
    free_mb = None
    idxs = set(_gpu_sel_list(gpu_sel))
    if idxs:
        frees = [(g.get('memory_total') or 0) - (g.get('memory_used') or 0)
                 for g in _gpus() if str(g.get('index')) in idxs]
        if frees:
            # Multi-GPU here is DDP: the model is REPLICATED per rank, so
            # fit is judged against the least-free selected card — never the sum.
            free_mb = min(frees)
    return presets.estimate(size, p, seq=seq, batch=batch, free_mb=free_mb)


@_bp.route('/estimate')
def estimate():
    est = _estimate_for(request.args.get('model'), request.args.get('preset'),
                        request.args.get('gpus') or request.args.get('gpu'),
                        request.args.get('seq'), request.args.get('batch'))
    return jsonify({'ok': bool(est), 'estimate': est})


# --------------------------------------------------------------- datasets

@_bp.route('/datasets')
def get_datasets():
    return jsonify({'ok': True, 'datasets': datasets.list_datasets()})


@_bp.route('/datasets/import', methods=['POST'])
def datasets_import():
    body = request.get_json(silent=True) or {}
    if not body.get('path'):
        return jsonify({'error': 'path required'}), 400
    try:
        res = datasets.import_path(body['path'], body.get('name') or '')
    except (ValueError, OSError) as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'success': True, 'dataset': res})


@_bp.route('/datasets/sample', methods=['POST'])
def datasets_sample():
    return jsonify({'success': True, 'dataset': datasets.install_sample()})


@_bp.route('/datasets/hf_search')
def datasets_hf_search():
    """Search HuggingFace datasets (name/downloads/tags) — feeds the one-click
    download in the Training card's data library. No backend needed: this is
    just a search."""
    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify({'error': 'q required'}), 400
    try:
        return jsonify({'success': True, 'results': datasets.hf_search(q)})
    except Exception as exc:
        return jsonify({'error': f'HuggingFace search failed: {str(exc)[:160]}'}), 502


@_bp.route('/datasets/add', methods=['POST'])
def datasets_add():
    """Add your own training data: {name, content} where content is pasted or
    uploaded JSONL/JSON (chat or alpaca rows). Validated like any import."""
    body = request.get_json(silent=True) or {}
    try:
        res = datasets.add_content(body.get('name') or '', body.get('content') or '',
                                   body.get('source') or 'pasted')
    except (ValueError, OSError) as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify({'success': True, 'dataset': res})


@_bp.route('/datasets/catalog')
def datasets_catalog():
    """Curated dataset library (Chat/Code/Math/Tool/Reasoning/Multilingual) with
    live HF metadata, license + size band, page links and on-disk state. No
    backend needed to list — only to download."""
    return jsonify({'success': True,
                    **datasets.catalog(refresh=request.args.get('refresh') == '1')})


@_bp.route('/datasets/download', methods=['POST'])
def datasets_download():
    body = request.get_json(silent=True) or {}
    if not (body.get('hf_id') or '').strip():
        return jsonify({'error': 'hf_id required (e.g. "tatsu-lab/alpaca")'}), 400
    # Allow-list the values that land in the downloader's argv (CodeQL
    # #218: py/command-line-injection). 'hf_id' is arbitrary user input —
    # the HF search box can pick any repo — so it gets a strict id class,
    # and split/subset get name classes. This raises -> 400 before any
    # subprocess is built.
    try:
        hf_id = security.safe_id(body.get('hf_id'), 'hf_id')
        split = security.safe_token(body.get('split'), 'split', default='train')
        subset = security.safe_token(body.get('subset'), 'subset')
    except security.UnsafeValue as exc:
        return jsonify({'error': str(exc)}), 400
    backend = engines.detect()
    if not backend.get('installed'):
        return jsonify({'error': 'Install the Unsloth backend first — downloads run '
                                 'inside its environment.'}), 400
    try:
        max_records = max(1, min(50000, int(body.get('max_records') or 2000)))
    except (TypeError, ValueError):
        max_records = 2000
    cmd, slug, log = datasets.download_cmd(
        Path(pc.venv_bin(backend['venv'], 'python')), hf_id,
        split, subset, max_records)
    # Data args travel via HF_* env vars — the request body never reaches
    # argv (CodeQL #218 closed structurally; validators stay as defense in
    # depth). out_dir must match the slug download_cmd reserved.
    env = datasets.download_env(hf_id, split, subset, max_records,
                                out_dir=datasets.DATASETS / slug)
    job_id = runs.launch('dataset_download', cmd, log, env=env)
    return jsonify({'success': True, 'job': job_id, 'dataset': slug})


@_bp.route('/datasets/<dsid>', methods=['DELETE'])
def datasets_delete(dsid):
    try:
        dsid = security.safe_slug(dsid, 'dataset id')
    except security.UnsafeValue:
        return jsonify({'error': 'invalid dataset id'}), 400
    d = DATASETS / dsid
    if not d.is_dir():
        return jsonify({'error': 'not found'}), 404
    shutil.rmtree(d, ignore_errors=True)
    return jsonify({'success': True})


# ------------------------------------------------------------------ runs

@_bp.route('/runs')
def get_runs():
    return jsonify({'ok': True, 'runs': runs.list_runs()})


@_bp.route('/runs', methods=['POST'])
def runs_start():
    body = request.get_json(silent=True) or {}
    p = presets.preset(body.get('preset') or 'qlora-r16')
    if not p:
        return jsonify({'error': 'unknown preset'}), 400
    m = _resolve_model(body.get('model') or '')
    if not m:
        return jsonify({'error': 'unknown base model'}), 400
    if m.get('trainable') is False:
        return jsonify({'error': f'base model unusable for training: {m.get("reason")}'}), 400
    ds = datasets.find(body.get('dataset') or '')
    if not ds:
        return jsonify({'error': 'unknown dataset'}), 400
    # GPU selection: one or more cards (max 4), one vendor — DDP replicates
    # the model per rank; mixed AMD+NVIDIA DDP is impossible (guarded here).
    gpu_sel = body.get('gpus') if body.get('gpus') is not None else body.get('gpu')
    gpus = _gpu_sel_list(gpu_sel)
    known = {str(g.get('index')): g for g in _gpus()}
    unknown = [g for g in gpus if g not in known]
    if unknown:
        return jsonify({'error': f"unknown GPU index: {', '.join(unknown)}"}), 400
    if len(gpus) > 4:
        return jsonify({'error': 'at most 4 GPUs per training run'}), 400
    if len({(known[g].get('vendor') or '').lower() for g in gpus}) > 1:
        return jsonify({'error': 'mixed-vendor GPU sets cannot train together '
                                 '(multi-GPU DDP needs one vendor)'}), 400
    est = _estimate_for(m['name'], p['id'], gpus,
                        body.get('seq'), body.get('batch'))
    params = {'model': m['path'], 'model_name': m['name'], 'dataset': ds.name,
              'data_file': str(ds / 'data.jsonl'), 'preset': p,
              'gpus': [int(g) for g in gpus],
              'gpu': int(gpus[0]) if len(gpus) == 1 else None,
              'seq': body.get('seq'), 'batch': body.get('batch'),
              'epochs': body.get('epochs'), 'max_steps': body.get('max_steps'),
              'name': body.get('name') or m['name'], 'force': bool(body.get('force')),
              'template': str(body.get('template') or 'qwen3'), 'estimate': est}
    engine = str(body.get('engine') or 'unsloth')
    if engine not in ('unsloth', 'llamafactory'):
        engine = 'unsloth'
    rec, err = runs.create_run(params, engines.detect_engine(engine), engine=engine)
    if err:
        return jsonify({'error': err}), 400
    return jsonify({'success': True, 'run': rec})


@_bp.route('/runs/<rid>/stop', methods=['POST'])
def runs_stop(rid):
    # run ids are unique_slug() outputs; anything else (e.g. '..') must never
    # reach RUNS / rid / 'record.json'
    try:
        rid = security.safe_slug(rid, 'run id')
    except security.UnsafeValue:
        return jsonify({'success': False, 'error': 'invalid run id',
                        'message': 'invalid run id'}), 400
    return jsonify(runs.stop_run(rid))


@_bp.route('/runs/<rid>/log')
def runs_log(rid):
    try:
        rid = security.safe_slug(rid, 'run id')
    except security.UnsafeValue:
        return jsonify({'success': False, 'error': 'invalid run id',
                        'message': 'invalid run id'}), 400
    return jsonify({'ok': True, 'log': runs.run_log(rid, int(request.args.get('lines', 300)))})


# -------------------------------------------------------------- adapters

@_bp.route('/adapters')
def get_adapters():
    return jsonify({'ok': True, 'adapters': adapters.list_adapters()})


@_bp.route('/adapters/<aid>', methods=['DELETE'])
def adapters_delete(aid):
    d = adapters.find(aid)
    if not d:
        return jsonify({'error': 'not found'}), 404
    for r in runs.list_runs():
        if r.get('adapter_id') == aid and r.get('status') == 'running':
            return jsonify({'error': 'run still writing this adapter'}), 400
    shutil.rmtree(d, ignore_errors=True)
    return jsonify({'success': True})
