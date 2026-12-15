"""Dataset library under ~/train/datasets.

A dataset is a folder with data.jsonl + meta.json. Two formats are accepted
and normalized on import:
  alpaca    {"instruction": ..., "input": ..., "output": ...}
  sharegpt  {"messages": [{"role": "user", "content": ...}, ...]}
The run script feeds both to TRL's SFTTrainer (messages pass through the
model's chat template; alpaca rows are converted to messages first).
"""
import json
import shutil
import time
import urllib.request
from pathlib import Path

from .paths import DATASETS, LOGS, read_json, slugify, unique_slug, write_json
from . import security

_KINDS = ('alpaca', 'sharegpt')


def _describe(d):
    return {'id': d.name, 'kind': (d / 'meta.json').exists()
            and read_json(d / 'meta.json', {}).get('kind') or 'unknown',
            'path': str(d / 'data.jsonl')}


def validate_file(path: Path, max_scan=500):
    """Return (kind, count) or raise ValueError."""
    path = Path(path)
    if not path.is_file():
        raise ValueError('not a file')
    kind, count = None, 0
    with open(path, 'r', encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise ValueError(f'line {count + 1}: not valid JSON (expected .jsonl)')
            if isinstance(row, dict):
                if 'messages' in row or 'conversations' in row:
                    k = 'sharegpt'
                elif 'instruction' in row and 'output' in row:
                    k = 'alpaca'
                else:
                    raise ValueError(
                        f'line {count + 1}: rows need "messages" (chat) or '
                        '"instruction"+"output" (alpaca) keys')
                if kind and kind != k:
                    raise ValueError('mixed formats — pick one per dataset')
                kind = k
            count += 1
            if count >= max_scan:
                break
    if not kind:
        raise ValueError('no usable rows')
    return kind, count


def list_datasets():
    out = []
    try:
        for d in sorted(DATASETS.iterdir()):
            if d.is_dir() and (d / 'data.jsonl').exists():
                meta = read_json(d / 'meta.json', {}) or {}
                try:
                    n = sum(1 for l in open(d / 'data.jsonl', encoding='utf-8', errors='ignore') if l.strip())
                except OSError:
                    n = 0
                out.append({'id': d.name, 'path': str(d / 'data.jsonl'), 'kind': meta.get('kind', 'unknown'),
                            'records': meta.get('count') or n, 'source': meta.get('source', ''),
                            'created': meta.get('created', '')})
    except OSError:
        pass
    return out


def find(dataset_id):
    d = DATASETS / dataset_id
    if d.is_dir() and (d / 'data.jsonl').exists():
        return d
    return None


def import_path(src: str, name: str = ''):
    p = Path(src).expanduser().resolve()
    kind, count = validate_file(p)
    slug = unique_slug(DATASETS, name or p.stem)
    d = DATASETS / slug
    d.mkdir(parents=True)
    shutil.copy2(p, d / 'data.jsonl')
    write_json(d / 'meta.json', {'name': slug, 'kind': kind, 'count': count,
                                 'source': str(p), 'created': _now()})
    return {'id': slug, 'kind': kind, 'records': count}


_SAMPLE = [
    ("Rewrite formally", "", "Hey, the app broke again, fix it pls.",
     "The application has encountered an error again. Could you please investigate and resolve it?"),
    ("Rewrite formally", "", "yo whats the eta on the report",
     "Could you please provide the expected completion time for the report?"),
    ("Summarize", "", "The team met for three hours on Tuesday and decided to postpone the launch "
     "by two weeks because two critical bugs remain in the payment flow.",
     "Launch postponed two weeks over two payment-flow bugs (3-hour Tuesday meeting)."),
    ("Summarize", "", "Our Q3 revenue grew 18% year over year, driven mostly by enterprise renewals, "
     "while churn stayed flat at 2.1%.",
     "Q3: +18% YoY revenue on enterprise renewals; churn flat at 2.1%."),
    ("Extract names", "", "Alice reviewed the ticket before handing it to Bob and Carol.",
     "Alice, Bob, Carol"),
    ("Extract dates", "", "The contract was signed on March 3, 2025 and expires in 2028.",
     "2025-03-03; 2028"),
    ("Rewrite formally", "", "that meeting was a waste of time honestly.",
     "In my assessment, the meeting was not productive."),
    ("Summarize", "", "Migrating the database took the whole weekend; we validated row counts, "
     "fixed one encoding issue, and the cutover finished Sunday night.",
     "Weekend database migration completed Sunday night after fixing one encoding issue."),
]


def install_sample():
    slug = unique_slug(DATASETS, 'sample-instruct')
    d = DATASETS / slug
    d.mkdir(parents=True)
    with open(d / 'data.jsonl', 'w', encoding='utf-8') as f:
        for inst, inp, out_row, _ in _SAMPLE * 3:
            f.write(json.dumps({'instruction': inst, 'input': inp, 'output': out_row},
                               ensure_ascii=False) + '\n')
    write_json(d / 'meta.json', {'name': slug, 'kind': 'alpaca', 'count': len(_SAMPLE) * 3,
                                 'source': 'built-in sample (synthetic)', 'created': _now()})
    return {'id': slug, 'kind': 'alpaca', 'records': len(_SAMPLE) * 3}


def hf_search(q: str, limit: int = 18):
    """Search Hugging Face datasets for one-click training-data downloads.
    Gated/private repos are skipped — the downloader has no HF login, so they
    could never fetch."""
    import json as _json
    import urllib.parse
    import urllib.request
    url = ('https://huggingface.co/api/datasets?search=' + urllib.parse.quote(q)
           + '&sort=downloads&direction=-1&limit=' + str(int(limit)))
    req = urllib.request.Request(url, headers={'User-Agent': 'llm-manager'})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = _json.loads(r.read().decode('utf-8', 'replace'))
    out = []
    for m in data:
        if m.get('gated') or m.get('private'):
            continue
        out.append({'id': m.get('id') or m.get('_id') or '',
                    'downloads': m.get('downloads') or 0,
                    'likes': m.get('likes') or 0,
                    'tags': (m.get('tags') or [])[:4],
                    'updated': (m.get('lastModified') or '')[:10]})
    return [m for m in out if m['id']]


def add_content(name: str, content: str, source: str = 'pasted'):
    """Own training data: pasted or uploaded text (JSON array or JSONL, chat
    or alpaca rows) becomes a library dataset through the same validation as
    every other import — bad JSON fails with the offending line, not silently."""
    txt = (content or '').strip()
    if not txt:
        raise ValueError('no data — paste JSONL/JSON rows or pick a .jsonl/.json file')
    if len(txt) > 40_000_000:
        raise ValueError('data too large (over 40 MB) — copy it to disk and import by path instead')
    rows = None
    if txt.startswith('['):
        try:
            data = json.loads(txt)
            if isinstance(data, list) and data:
                rows = [json.dumps(r, ensure_ascii=False) for r in data if isinstance(r, dict)]
        except ValueError:
            rows = None
    if rows is None:
        rows = []
        for i, ln in enumerate((ln for ln in txt.splitlines() if ln.strip()), 1):
            try:
                obj = json.loads(ln)
            except ValueError:
                raise ValueError(f'line {i} is not valid JSON: {ln[:70]}')
            if not isinstance(obj, dict):
                raise ValueError(f'line {i} is not a JSON object')
            rows.append(json.dumps(obj, ensure_ascii=False))
    if not rows:
        raise ValueError('no JSON rows found')
    import tempfile
    with tempfile.NamedTemporaryFile('w', suffix='.jsonl', delete=False, encoding='utf-8') as fh:
        fh.write('\n'.join(rows) + '\n')
        tmp = Path(fh.name)
    try:
        res = import_path(str(tmp), name)
    finally:
        tmp.unlink(missing_ok=True)
    meta = read_json(DATASETS / res['id'] / 'meta.json', {})
    if meta:
        meta['source'] = source or 'pasted'
        write_json(DATASETS / res['id'] / 'meta.json', meta)
    return res


def download_cmd(venv_python: Path, hf_id: str, split: str = 'train',
                 subset: str = '', max_records: int = 2000):
    """Command that runs inside the Unsloth venv (its `datasets` package) and
    writes a normalized dataset folder. Returns (cmd, expected_id, log_file).

    Defense in depth: every value that goes into argv is re-validated here
    (the API route already allow-lists; CodeQL #218 is satisfied by the
    sanitizer on the flow, and this keeps direct callers honest too).
    """
    hf_id = security.safe_id(hf_id, 'hf_id')
    split = security.safe_token(split, 'split', default='train')
    subset = security.safe_token(subset, 'subset')
    slug = unique_slug(DATASETS, hf_id.split('/')[-1] or 'hf-dataset')
    d = DATASETS / slug
    script = LOGS / f'hfget-{slug}.py'
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(_HF_SCRIPT, encoding='utf-8')
    cmd = [str(venv_python), str(script), hf_id, split, subset or '', str(int(max_records)), str(d)]
    return cmd, slug, LOGS / f'hfget-{slug}.log'


_HF_SCRIPT = '''"""Fetch a HuggingFace dataset and normalize it to alpaca-style jsonl."""
import json, sys
from datasets import load_dataset

hf_id, split, subset, max_records, out_dir = sys.argv[1:6]
max_records = max(1, int(max_records))
import os, pathlib
out = pathlib.Path(out_dir); (out / "stage").mkdir(parents=True, exist_ok=True)

def pick(row):
    keys = {k.lower(): k for k in row.keys()}
    def g(*names):
        for n in names:
            if n in keys: return row[keys[n]]
        return None
    msgs = g("messages", "conversations")
    if isinstance(msgs, list) and msgs:
        # Normalize turn keys: legacy ShareGPT rows use {"from","value"}
        # which the chat template rejects; map to role/content, drop rows
        # with roles we can't render.
        norm, ok = [], True
        for m in msgs:
            if not isinstance(m, dict):
                ok = False; break
            r = m.get("role") or m.get("from")
            c = m.get("content")
            if c is None:
                c = m.get("value")
            rmap = {"human": "user", "gpt": "assistant", "chatgpt": "assistant",
                    "bing": "assistant", "bard": "assistant", "model": "assistant"}
            if isinstance(r, str):
                r = rmap.get(r.lower(), r.lower())
            if r not in ("system", "user", "assistant", "tool") or c is None:
                ok = False; break
            norm.append({"role": r, "content": str(c)})
        if ok and norm:
            return {"messages": norm}
    instr = g("instruction", "question", "prompt", "input_prompt", "problem", "query")
    inp = g("input", "context")
    outp = g("output", "answer", "response", "completion", "solution",
             "generated_solution", "complex_cot")
    if outp is None and isinstance(row.get("messages"), list):
        return None
    if instr is None or outp is None:
        return None
    return {"instruction": str(instr), "input": str(inp or ""), "output": str(outp)}

kw = {"split": split}
if subset: kw["name"] = subset
ds = load_dataset(hf_id, **kw)
kind, n = None, 0
tmp = out / "stage" / "data.jsonl"
with open(tmp, "w", encoding="utf-8") as f:
    for row in ds:
        rec = pick(row)
        if not rec: continue
        if kind is None:
            kind = "sharegpt" if "messages" in rec else "alpaca"
        f.write(json.dumps(rec, ensure_ascii=False) + "\\n")
        n += 1
        if n >= max_records: break
if n == 0:
    print("ERROR: no usable rows (columns not recognized)")
    sys.exit(3)
tmp.replace(out / "data.jsonl")
with open(out / "meta.json", "w", encoding="utf-8") as f:
    json.dump({"kind": kind, "count": n, "source": f"hf:{hf_id}/{split}",
               "created": __import__("datetime").datetime.now().isoformat()}, f)
print(f"OK {n} rows ({kind}) -> {out}")
'''


def _now():
    return time.strftime('%Y-%m-%dT%H:%M:%S')


# ------------------------------------------------------------- dataset catalog
# Curated, hand-verified list of open HuggingFace training datasets that this
# card's downloader can actually use: public + non-gated (gated/private repos
# answer 401 without an HF login, so they are deliberately not listed), and
# whose columns normalize through _HF_SCRIPT's pick(). cat/blurb are UI
# labels — "what you're getting" — while licenses, row-count bands and
# popularity are pulled live from the HF API and cached (24h sidecar).
_CATALOG = [
    # ── Chat / general instruct ─────────────────────────────────────────────
    dict(id='allenai/tulu-3-sft-mixture', cat='Chat',
         blurb='AllenAI Tulu-3 mix — the standard modern SFT blend of multi-source instruction/chat data.'),
    dict(id='HuggingFaceH4/ultrachat_200k', cat='Chat',
         blurb='200k filtered multi-turn dialogues (the UltraChat set behind many instruct models).'),
    dict(id='HuggingFaceTB/smoltalk', subset='openhermes-100k', cat='Chat',
         blurb='SmolTalk suite, OpenHermes-100k subset — 100k clean general-assistant chat rows.'),
    dict(id='Magpie-Align/Magpie-Llama-3.1-Pro-300K-Filtered', cat='Chat',
         blurb='300k synthetic multi-turn chats generated and quality-scored by Llama-3.1-Pro.'),
    dict(id='WizardLM/WizardLM_evol_instruct_V2_196k', cat='Chat',
         blurb='Evol-Instruct v2 — 196k progressively harder instruction/response pairs.'),
    dict(id='Aeala/ShareGPT_Vicuna_unfiltered', cat='Chat',
         blurb='Real ShareGPT conversations with the model (legacy turns normalized to role/content on download).'),
    # ── Code ────────────────────────────────────────────────────────────────
    dict(id='sahil2801/CodeAlpaca-20k', cat='Code',
         blurb='The classic 20k coding instruction set — short tasks with worked answers.'),
    dict(id='theblackcat102/evol-codealpaca-v1', cat='Code',
         blurb='111k evolved code tasks across many languages and formats.'),
    dict(id='TokenBender/code_instructions_122k_alpaca_style', cat='Code',
         blurb='122k code instruction/answer pairs in alpaca format.'),
    dict(id='iamtarun/python_code_instructions_18k_alpaca', cat='Code',
         blurb='18k Python-only tasks with complete code answers.'),
    dict(id='flytech/python-codes-25k', cat='Code',
         blurb='25k Python generation tasks (instruction → working code).'),
    dict(id='nvidia/OpenCodeInstruct', cat='Code',
         blurb='60k+ code problem/solution pairs across languages, many with tests.'),
    # ── Math ────────────────────────────────────────────────────────────────
    dict(id='nvidia/OpenMathInstruct-2', cat='Math',
         blurb='Millions of chain-of-thought math solutions (Llama-3.1-405B-distilled); we store the first N.'),
    dict(id='meta-math/MetaMathQA', cat='Math',
         blurb='395k GSM8K problems rewritten for diversity — the MetaMath recipe.'),
    dict(id='openai/gsm8k', subset='main', cat='Math',
         blurb='Grade-school math word problems with step-by-step answers.'),
    dict(id='microsoft/orca-math-word-problems-200k', cat='Math',
         blurb='200k synthetic grade-school problems with chain-of-thought answers.'),
    dict(id='simplescaling/s1K', cat='Math',
         blurb='59k curated STEM problems with carefully distilled reasoning traces.'),
    # ── Tool / function calling ─────────────────────────────────────────────
    dict(id='NousResearch/hermes-function-calling-v1', subset='func_calling', cat='Tool-calling',
         blurb="Nous Hermes function-calling mixes — single-turn tool calls with JSON schemas."),
    dict(id='glaiveai/glaive-function-calling-v2', cat='Tool-calling',
         blurb='113k multi-turn API-call dialogues with function schemas in each row.'),
    dict(id='lockon/xlam-function-calling-60k', subset='dataset', cat='Tool-calling',
         blurb='Salesforce xLAM — 60k single-shot tool selections over JSON APIs.'),
    # ── Reasoning / chain-of-thought ────────────────────────────────────────
    dict(id='AI-MO/NuminaMath-CoT', cat='Reasoning',
         blurb='860k textbook/competition math problems with explicit CoT solutions.'),
    dict(id='open-r1/OpenR1-Math-220k', cat='Reasoning',
         blurb='200k+ math/science reasoning traces distilled for the Open-R1 effort.'),
    dict(id='FreedomIntelligence/medical-o1-reasoning-SFT', cat='Reasoning',
         blurb='30k medical questions with long o1-style reasoning chains.'),
    # ── Multilingual ────────────────────────────────────────────────────────
    dict(id='CohereForAI/aya_dataset', cat='Multilingual',
         blurb='289k user-assistant dialogues across 65 languages (Cohere Aya collection).'),
    dict(id='nvidia/Nemotron-SFT-Multilingual-v2', cat='Multilingual',
         blurb='Instruction-following data in 22 languages, aligned rewrites from Nemotron.'),
    dict(id='shareAI/ShareGPT-Chinese-English-90k', cat='Multilingual',
         blurb='90k ShareGPT conversations, Chinese/English aligned.'),
    dict(id='bertin-project/alpaca-spanish', cat='Multilingual',
         blurb='Community Spanish Alpaca translation (52k rows).'),
    dict(id='FreedomIntelligence/alpaca-gpt4-spanish', cat='Multilingual',
         blurb='Spanish GPT-4 Alpaca set — GPT-4 generated responses in Spanish.'),
    dict(id='HuggingFaceH4/Multilingual-Thinking', cat='Multilingual',
         blurb='s1K reasoning problems translated into 180+ languages (with CoT).'),
    # ── Domain ──────────────────────────────────────────────────────────────
    dict(id='medalpaca/medical_meadow_medical_flashcards', cat='Domain (medical)',
         blurb='38k medical flashcard Q&A — clinical facts in instruction form.'),
]

_CAT_TTL = 24 * 3600
_CAT_FILE = Path(__file__).resolve().parent / 'data' / 'train_ds_catalog.json'
_cat_cache = {'ts': 0.0, 'items': None}


def _rows_band(tag: str) -> str:
    """HF size_categories band -> human label ('100K<n<1M' -> '100K-1M rows')."""
    if not tag:
        return ''
    if '<n<' in tag:
        lo, hi = tag.split('<n<', 1)
        return f'{lo}-{hi} rows'
    if tag.startswith('n<'):
        return f'under {tag[2:].upper()} rows'
    return tag + ' rows'


def catalog(refresh: bool = False):
    """Curated datasets + live HF metadata (license, size band, downloads).

    `downloaded` is always recomputed fresh from ~/train/datasets meta.json
    so the UI can show its state and offer delete without another round-trip.
    Falls back to the 24h sidecar, then to the static list, when HF is
    unreachable — the catalog itself never depends on the network.
    """
    now = time.time()
    items = None
    if not refresh and _cat_cache['items'] and now - _cat_cache['ts'] < _CAT_TTL:
        items = _cat_cache['items']
    else:
        fresh = []
        for e in _CATALOG:
            item = dict(e)
            try:
                req = urllib.request.Request(
                    f'https://huggingface.co/api/datasets/{e["id"]}',
                    headers={'User-Agent': 'llm-manager'})
                with urllib.request.urlopen(req, timeout=12) as r:
                    m = json.loads(r.read().decode())
                tags = m.get('tags') or []
                item['license'] = next((t.split(':')[-1] for t in tags
                                        if t.startswith('license:')), '')
                band = next((t for t in tags if t.startswith('size_categories:')), '')
                item['rows'] = _rows_band(band.split(':')[-1]) if band else ''
                item['downloads'] = m.get('downloads') or 0
                item['likes'] = m.get('likes') or 0
                item['updated'] = (m.get('lastModified') or '')[:10]
            except Exception:
                pass  # static row without live metadata
            fresh.append(item)
        items = fresh
        _cat_cache.update({'ts': now, 'items': items})
        try:
            _CAT_FILE.parent.mkdir(parents=True, exist_ok=True)
            _CAT_FILE.write_text(json.dumps(items), encoding='utf-8')
        except OSError:
            pass
    if not items:
        try:
            items = json.loads(_CAT_FILE.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            items = [dict(e, license='', rows='', downloads=0, likes=0, updated='')
                     for e in _CATALOG]
    srcs = {}
    if DATASETS.exists():
        for d in DATASETS.iterdir():
            if d.is_dir():
                srcs.setdefault(read_json(d / 'meta.json', {}).get('source', ''), d.name)
    for e in items:
        src = f"hf:{e['id']}/{e.get('split') or 'train'}"
        e['downloaded'] = src in srcs
        if src in srcs:
            e['local_id'] = srcs[src]  # lets the catalog row delete the local copy
    return {'datasets': items, 'fetched_at': _now()}
