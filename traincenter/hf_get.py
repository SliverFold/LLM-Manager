# Fixed downloader script executed inside the Unsloth venv (CodeQL #218:
# the subprocess runs THIS checked-in constant program; every user-supplied
# value arrives through the environment (HF_* vars), never argv — taint from
# the HTTP request never reaches the command line at all). The values are
# still allow-listed by traincenter/security before they are exported.
# Keep in sync with datasets.download_cmd.
"""Fetch a HuggingFace dataset and normalize to alpaca-style jsonl."""
import json, os, sys

# This file lives next to our own datasets.py; when run as a script its
# directory becomes sys.path[0], which would shadow HuggingFace's `datasets`
# package with ours. Drop the script directory from the import path first.
import pathlib as _pl
_here = str(_pl.Path(__file__).resolve().parent)
sys.path[:] = [p for p in sys.path if not p or _pl.Path(p).resolve() != _pl.Path(_here)]

from datasets import load_dataset

hf_id = os.environ["HF_ID"]
split = os.environ.get("HF_SPLIT", "train")
subset = os.environ.get("HF_SUBSET", "")
max_records = int(os.environ.get("HF_MAX", "2000"))
out_dir = os.environ["HF_OUT"]
max_records = max(1, int(max_records))
import pathlib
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
