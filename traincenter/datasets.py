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
from pathlib import Path

from .paths import DATASETS, LOGS, read_json, slugify, unique_slug, write_json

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
    writes a normalized dataset folder. Returns (cmd, expected_id, log_file)."""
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
        return {"messages": msgs}
    instr = g("instruction", "question", "prompt", "input_prompt")
    inp = g("input", "context")
    outp = g("output", "answer", "response", "completion")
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
