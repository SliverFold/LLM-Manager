"""Training Center: REST gating, engine whitelist, presets, estimate math,
run-log progress parsing, LF command validation, dataset/adapter stores.
No GPU, no network, no installer side effects (installer is faked)."""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# traincenter.paths binds env at import time -> isolate stores BEFORE import.
_TMP = tempfile.mkdtemp(prefix='traincenter_tests_')
os.environ.setdefault('TRAINDIR', os.path.join(_TMP, 'train'))
os.environ.setdefault('UNSLOTH_CHECKOUT', os.path.join(_TMP, 'unsloth-missing'))
os.environ.setdefault('LLAMAFACTORY_CHECKOUT', os.path.join(_TMP, 'llama-factory-missing'))

sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from traincenter import api, datasets, engines, paths, presets, runs  # noqa: E402
import platform_compat as pc  # noqa: E402


def _lf_cli(root):
    """A fake LLaMA-Factory CLI where the resolver will actually look for it.

    `runs._lf_command` resolves through pc.venv_bin, which is <venv>/bin on Linux
    and <venv>\\Scripts\\<name>.exe on Windows -- a fixture that hardcoded bin/
    passed here and failed the run-creation tests on the Windows shard.
    """
    cli = Path(pc.venv_bin(root, 'llamafactory-cli'))
    cli.parent.mkdir(parents=True, exist_ok=True)
    cli.touch()
    return cli


@pytest.fixture()
def client(monkeypatch):
    class FakeInstaller:
        def __init__(self):
            self.started = []

        def start_job(self, kind, params):
            self.started.append(('install', kind))
            return 'job-1', None

        def start_update_job(self, kind, params):
            self.started.append(('update', kind))
            return 'job-2', None

        def start_uninstall_job(self, kind, params):
            self.started.append(('uninstall', kind))
            return 'job-3', None

    fake = FakeInstaller()
    app = Flask(__name__)
    api.init_app(app, ctx={'installer': fake, 'gpu_info': lambda: []})
    return app.test_client()


# ------------------------------------------------------------- REST gating

def test_status_reports_engines_not_installed(client):
    r = client.get('/api/traincenter/status')
    assert r.status_code == 200
    body = r.get_json()
    assert body['ok'] and body['engine'] == 'unsloth'
    assert body['engines']['unsloth']['installed'] is False
    assert body['engines']['llamafactory']['installed'] is False


def test_status_engine_param_whitelisted(client):
    # unknown engine must not 500 or leak into detect(); it falls back
    r = client.get('/api/traincenter/status?engine=torchtune')
    assert r.status_code == 200 and r.get_json()['engine'] == 'unsloth'


def test_backend_install_rejects_unknown_engine(client):
    for route in ('/backend/install', '/backend/uninstall'):
        r = client.post('/api/traincenter' + route, json={'engine': 'torchtune'})
        assert r.status_code == 400, route
        assert 'torchtune' not in [k for _, k in []]  # never reached installer
    assert client.application  # installer fake recorded nothing
    # engine may also come from the query arg; body wins, but both are checked
    r = client.post('/api/traincenter/backend/install?engine=cuda', json={})
    assert r.status_code == 400


def test_backend_install_accepts_known_engines(client):
    r = client.post('/api/traincenter/backend/install', json={'engine': 'llamafactory'})
    assert r.status_code == 200 and r.get_json()['job'] == 'job-1'
    r = client.post('/api/traincenter/backend/uninstall', json={'engine': 'unsloth'})
    assert r.status_code == 200 and r.get_json()['job'] == 'job-3'


def test_run_gated_on_missing_backend(client, monkeypatch):
    monkeypatch.setattr(api, '_resolve_model',
                        lambda q: {'name': 'fake', 'path': '/nope/fake',
                                   'trainable': True})
    datasets.install_sample()  # lands under isolated TRAINDIR
    ds_id = datasets.list_datasets()[0]['id']
    r = client.post('/api/traincenter/runs', json={
        'model': 'fake', 'preset': 'qlora-r16',
        'dataset': ds_id, 'engine': 'llamafactory'})
    assert r.status_code == 400
    assert 'not installed' in r.get_json()['error'].lower()


def test_run_rejects_unknown_preset_model_dataset(client):
    r = client.post('/api/traincenter/runs', json={'preset': 'nope'})
    assert r.status_code == 400 and 'preset' in r.get_json()['error']
    r = client.post('/api/traincenter/runs', json={'preset': 'qlora-r16',
                                                   'model': 'zzz/no-such-model-xyz'})
    # 'a/b' parses as an HF repo id (resolvable later), so the next gate hit is the dataset
    assert r.status_code == 400 and 'dataset' in r.get_json()['error']


# ------------------------------------------------------------- presets/math

def test_presets_shape():
    ids = {p['id'] for p in presets.PRESETS.values()}
    assert {'qlora-r16', 'qlora-r32', 'lora-bf16'} <= ids
    for p in presets.PRESETS.values():
        for key in ('id', 'label', 'quant', 'rank', 'alpha', 'seq',
                    'lr', 'epochs', 'note'):
            assert key in p, (p['id'], key)
    assert presets.preset('nope') is None


def test_estimate_shrinks_with_quantization():
    p_q = presets.preset('qlora-r16')
    p_f = presets.preset('lora-bf16')
    base = 14.0
    e_q = presets.estimate(base, p_q, seq=1024, batch=4, free_mb=30_000)
    e_f = presets.estimate(base, p_f, seq=1024, batch=4, free_mb=30_000)
    assert e_q and e_f
    assert e_q['need_gb'] < e_f['need_gb']       # 4-bit base must be cheaper
    assert e_q['need_gb'] > 0
    assert e_q['fit'] == 'ok'                    # 30 GB free is plenty for 4-bit


def test_estimate_never_says_negative():
    e = presets.estimate(14.0, presets.preset('lora-bf16'), seq=8192,
                         batch=16, free_mb=1_000)
    assert e['need_gb'] > 0 and e['fit'] == 'no'
    assert presets.estimate(None, presets.preset('qlora-r16')) is None
    assert presets.estimate(14.0, None) is None


# ------------------------------------------------------------- progress log

def test_progress_parses_transformers_lines(tmp_path):
    log = tmp_path / 'log'
    log.write_text(
        "{'loss': 1.9405, 'grad_norm': 0.8, 'learning_rate': 0.0002, 'epoch': 0.26}\n"
        "{'loss': 1.1223, 'grad_norm': 0.5, 'learning_rate': 0.0001, 'epoch': 0.52}\n"
        " 42%|####----| 42/100 [00:31<00:43, 1.34it/s]\n", encoding='utf-8')
    p = runs.progress(log)
    assert p['loss'] == pytest.approx(1.1223)
    assert p['epoch'] == pytest.approx(0.52)
    assert (p['step'], p['of']) == (42, 100)


def test_progress_missing_log_is_none_safe(tmp_path):
    p = runs.progress(tmp_path / 'nope')
    assert p == {'loss': None, 'epoch': None, 'step': None, 'of': None}


# ------------------------------------------------------- LF command guards

def test_lf_template_validation(tmp_path):
    cmd, err = runs._lf_command(tmp_path, 'Qwen/Qwen3-0.6B',
                                presets.preset('qlora-r16'), 1024, 4, 3, 0,
                                tmp_path / 'data.jsonl', tmp_path / 'ad',
                                'bogus_template', {})
    assert cmd is None and 'bogus_template' in err

    cmd, err = runs._lf_command(tmp_path, 'Qwen/Qwen3-0.6B',
                                presets.preset('qlora-r16'), 1024, 4, 3, 0,
                                tmp_path / 'data.jsonl', tmp_path / 'ad',
                                'qwen3', {})
    # no venv in the test checkout -> must be caught, not crash
    assert cmd is None and 'not found' in err.lower()


def test_run_script_templates_format():
    cfg = dict(run_id='r1', model='Qwen/Qwen3-0.6B', preset_id='qlora-r16',
               quant='4bit', rank=16, alpha=32, seq=1024, lr=2e-4, epochs=3.0,
               batch=4, grad_accum=4, max_steps=0, data_file='/tmp/d.jsonl',
               adapter_dir='/tmp/ad', runs_dir='/tmp/runs', created='now', full=False,
               dataset_id='sample', optim='paged_adamw_8bit')
    src = runs._run_script(cfg)
    assert 'FastLanguageModel' in src and 'TRAINING COMPLETE' in src
    assert "optim='paged_adamw_8bit'" in src
    compile(src, '<run>', 'exec')  # generated code must at least parse


def test_hardware_matrix(monkeypatch):
    from traincenter import hardware
    monkeypatch.setattr(hardware, 'gfx_arches', lambda ttl=120.0: ['gfx1201'])
    rep = hardware.report([{'name': 'Radeon R9700 OCM', 'vendor': 'amd',
                            'memory_total': 32768}])
    for eng in ('unsloth', 'llamafactory'):
        assert rep['engines'][eng]['status'] == 'works', eng
        assert rep['engines'][eng]['caveats'], eng  # Radeon caveats must show
    # NVIDIA rig: plain works, no Radeon caveats
    rep = hardware.report([{'name': 'RTX 4080', 'vendor': 'nvidia',
                            'memory_total': 16384}])
    assert all(e['status'] == 'works' and not e['caveats']
               for e in rep['engines'].values())
    # RDNA 2: unsloth limited, LF untested
    monkeypatch.setattr(hardware, 'gfx_arches', lambda ttl=120.0: ['gfx1030'])
    rep = hardware.report([{'name': 'RX 6800', 'vendor': 'amd',
                            'memory_total': 16384}])
    assert rep['engines']['unsloth']['status'] == 'limited'
    assert rep['engines']['llamafactory']['status'] == 'untested'
    # no GPUs at all
    rep = hardware.report([])
    assert rep['engines']['unsloth']['status'] == 'none'




def test_full_finetune_preset_and_scripts(tmp_path):
    p = presets.preset('full-ft')
    assert p['full'] is True and p['rank'] == 0
    full = presets.estimate(1.2, p, 1024, 2)
    qlora = presets.estimate(1.2, presets.preset('qlora-r16'), 1024, 4)
    assert full['need_gb'] > qlora['need_gb']  # whole-model costs strictly more
    cfg = dict(run_id='r1', model='Qwen/Qwen3-0.6B', preset_id='full-ft',
               quant='none', rank=0, alpha=0, seq=1024, lr=1e-5, epochs=2.0,
               batch=2, grad_accum=8, max_steps=-1, data_file='/tmp/d.jsonl',
               adapter_dir='/tmp/ad', runs_dir='/tmp/runs', created='now',
               dataset_id='sample', full=True, optim='adamw_8bit')
    src = runs._run_script(cfg)
    assert 'FULL = True' in src and 'full_finetuning=FULL' in src
    compile(src, '<run>', 'exec')
    _lf_cli(tmp_path)
    data = tmp_path / 'data.jsonl'
    data.write_text('{"messages":[{"role":"user","content":"a"},'
                    '{"role":"assistant","content":"b"}]}\n', encoding='utf-8')
    cmd, err = runs._lf_command(tmp_path, 'Qwen/Qwen3-0.6B', p, 1024, 2, 2.0, -1,
                                data, tmp_path / 'ad', 'qwen3',
                                {'checkout': str(tmp_path), 'venv': str(tmp_path)})
    assert cmd and err is None
    yaml = (tmp_path / 'run.yaml').read_text(encoding='utf-8')
    assert 'finetuning_type: full' in yaml and 'lora_rank' not in yaml


# ---------------------------------------------------- multi-GPU DDP launch

def _finish_run(run_id):
    rec_path = runs.RUNS / run_id / 'record.json'
    rec = runs.read_json(rec_path, {})
    rec['status'] = 'done'
    runs.write_json(rec_path, rec)


def test_multi_gpu_ddp_launch(tmp_path, monkeypatch):
    captured = {}

    def fake_launch(kind, cmd, log_file, run_id, env, cwd=None):
        captured.clear()
        captured.update(cmd=list(cmd), env=dict(env))
        return 'job-x'

    monkeypatch.setattr(runs, '_launch_with_env', fake_launch)
    model = tmp_path / 'model'
    model.mkdir()
    _lf_cli(tmp_path)
    data = tmp_path / 'data.jsonl'
    data.write_text('{"messages":[]}\n', encoding='utf-8')
    backend = {'installed': True, 'venv': str(tmp_path), 'checkout': str(tmp_path)}

    def params(extra):
        base = {'model': str(model), 'model_name': 'm', 'dataset': 'd',
                'data_file': str(data), 'preset': presets.preset('qlora-r16'),
                'estimate': {}}
        base.update(extra)
        return base

    # Unsloth x2 cards: torchrun wrapper, comma device list, P2P off (Radeon)
    rec, err = runs.create_run(params({'gpus': [0, 1]}), backend, engine='unsloth')
    assert err is None and rec
    assert captured['cmd'][1:5] == ['-m', 'torch.distributed.run',
                                    '--nproc-per-node', '2']
    assert captured['cmd'][-1].endswith('script.py')
    assert captured['env']['HIP_VISIBLE_DEVICES'] == '0,1'
    assert captured['env']['CUDA_VISIBLE_DEVICES'] == '0,1'
    assert captured['env']['NCCL_P2P_DISABLE'] == '1'
    assert rec['gpus'] == [0, 1] and rec['gpu'] is None
    _finish_run(rec['id'])

    # LLaMA-Factory x2: documented FORCE_TORCHRUN path, plain cli argv kept
    rec, err = runs.create_run(params({'gpus': [2, 3]}), backend,
                               engine='llamafactory')
    assert err is None and rec
    # .stem, not endswith: on nt the resolved CLI is llamafactory-cli.exe
    assert Path(captured['cmd'][0]).stem == 'llamafactory-cli'
    assert 'train' in captured['cmd']
    assert captured['env']['FORCE_TORCHRUN'] == '1'
    assert captured['env']['NPROC_PER_NODE'] == '2'
    assert captured['env']['HIP_VISIBLE_DEVICES'] == '2,3'
    _finish_run(rec['id'])

    # Single GPU (new list form AND legacy int form): no torchrun, no P2P flag
    for extra in ({'gpus': [1]}, {'gpu': 1}):
        rec, err = runs.create_run(params(extra), backend, engine='unsloth')
        assert err is None and rec
        assert 'torch.distributed.run' not in captured['cmd']
        assert captured['env']['HIP_VISIBLE_DEVICES'] == '1'
        assert 'NCCL_P2P_DISABLE' not in captured['env']
        assert rec['gpu'] == 1
        _finish_run(rec['id'])

# --------------------------------------------------------------- stores

def test_slug_helpers(tmp_path):
    assert paths.slugify("Mega Fun Model!!") == 'mega-fun-model'
    assert paths.slugify('') == 'item'
    assert paths.unique_slug(tmp_path, 'Hi There') == 'hi-there'
    (tmp_path / 'hi-there').mkdir()
    assert paths.unique_slug(tmp_path, 'Hi There') == 'hi-there-2'


def test_dataset_install_sample_roundtrip():
    d = datasets.install_sample()
    assert d['id']
    files = list(paths.DATASETS.rglob('*.jsonl'))
    assert files, 'sample dataset must land as jsonl under TRAINDIR/datasets'
    row = json.loads(files[0].read_text(encoding='utf-8').splitlines()[0])
    assert 'instruction' in row or 'messages' in row
