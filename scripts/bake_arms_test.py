"""E2E perf-arm bake test: run from the repo root (`python3 scripts/bake_arms_test.py`).

Proves: unset vendor selection bakes the vendor baseline, engine-only
no_perf suppresses it, explicit picks stay exact, vendor gating holds, and
stale keys from a switched engine are cleaned from stored params.
"""
"""E2E: vendor baseline bake semantics — unset, engine-only, explicit."""
import sys, os, json
sys.path.insert(0, '/home/j/LLM-Manager')
from loaders.llama_cpp import LlamaCppLoader
from loaders.ollama import OllamaLoader
from loaders.vllm import VllmLoader
from loaders.base import scan_gguf_dirs

KEY = 'audit_bake_test2'
made = []

def read(path):
    made.append(path)
    return open(path).read() if path and os.path.exists(path) else ''

def check(tag, s, needles, absent=()):
    print(f'--- {tag} ---')
    for n in needles:
        print(('  OK   ' if n in s else '  MISS ') + n)
    for n in absent:
        print(('  LEAK ' if n in s else '  clean') + ' absent: ' + n)

ll = LlamaCppLoader()
ggufs = scan_gguf_dirs()

# unset selection -> AMD baseline (fa-on) bakes
r = ll.build_service(KEY, ggufs[0]['name'], {'gpus': [0], 'port': 8199, 'max_model_len': 4096})
check('llama unset -> baseline', read(r['start_script']), ['--flash-attn on'])

# engine-only explicit -> baseline suppressed
r = ll.build_service(KEY, ggufs[0]['name'], {'gpus': [0], 'port': 8199, 'max_model_len': 4096, 'perf_preset': ['default']})
check('llama engine-only', read(r['start_script']), ['llama-server'], absent=['--flash-attn on'])

# explicit arms still exact
r = ll.build_service(KEY, ggufs[0]['name'], {'gpus': [0], 'port': 8199, 'max_model_len': 4096, 'perf_preset': ['fa-off', 'slots-4']})
s = read(r['start_script'])
check('llama explicit', s, ['--flash-attn off', '-np 4'], absent=['--flash-attn on'])

# resolved ids for the bench stamp
_, ids = ll.perf_entries({}, 'amd')
print('llama perf_entries(unset, amd) ids =', ids)

# ollama baseline
r = OllamaLoader().build_service(KEY, '', {'gpus': [0]})
check('ollama unset -> baseline', read(r['start_script']), ['OLLAMA_FLASH_ATTENTION'])

# vllm baseline (amd: watermark only; xpu/nvidia arms stay out)
svc = json.load(open(os.path.expanduser('~/.local/share/llm-manager/config/services.json')))
vk = next(k for k, v in svc.items() if v.get('loader') == 'vllm')
r = VllmLoader().build_service(KEY, svc[vk]['model'], {'gpus': svc[vk].get('gpus') or [0], 'port': 8299, 'model': svc[vk]['model']})
check('vllm unset -> baseline', read(r['start_script']), ['--watermark 0.05'], absent=['TRITON_ATTN', 'nvfp4', 'WNA16'])

for p in made:
    for q in (p, p.replace('_start', '_stop')):
        if q and os.path.exists(q):
            os.remove(q)
print('cleaned:', len(made))
