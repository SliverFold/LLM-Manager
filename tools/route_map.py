#!/usr/bin/env python3
"""Final pass: app.py's own routes (the dashboard API the shell fronts), with
calls into the repo's modules resolved so 'handler that shells out via
installer.*' is not mistaken for a config write.

Buckets per route (first match wins):
  answered    - already served locally by the Rust shell (list below)
  static      - serves bytes off disk (send_file / gallery)
  file_read   - reads config/artifact files; no process state, no caches
  cached_read - reads a module-level cache the backend must refresh first
  proc_state  - reaches psutil / subprocess / vendor CLI anywhere in the closure
  net_probe   - reaches another HTTP service
  write_cfg   - POST/PUT that only writes a state file
  control     - POST/PUT that starts/stops/installs/downloads/kills something
"""
import ast
import json
import sys
from collections import deque, Counter
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else "/home/j/LLM-Manager")
OUT = Path(sys.argv[2] if len(sys.argv) > 2 else "/tmp/route_map.json")
src = (ROOT / "app.py").read_text(encoding="utf-8", errors="replace")
tree = ast.parse(src)

# helper defs in app.py
defs = {n.name: n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

# calls that leave app.py: which repo module owns them
REPO_MODS = {"installer": "installer.py", "pc": "platform_compat.py",
             "frontends": "frontends.py", "peers": "peers.py",
             "mg": "media_gallery.py", "model_catalog": "model_catalog.py",
             "basalt": "basalt_tools.py", "get_loader": "loaders", "all_loaders": "loaders"}

# what the SHELL answers today (keep in step with lib.rs's routes; /.shell/info
# prints the live list)
ANSWERED = {"/api/card-order", "/api/chat-order", "/api/manager/version",
            "/api/settings", "/api/updater/mode", "/api/backups",
            "/api/service/<service_key>/logs", "/api/autostart", "/",
            "/api/comfyui/logs", "/api/media/backend/logs",
            "/api/model-access/friends"}

PROC_CALLS = {"check_output", "run", "Popen", "call", "check_call", "kill",
              "terminate", "system", "cpu_percent", "net_connections",
              "process_iter", "disk_usage", "virtual_memory", "memory_percent",
              "create_connection", "waitpid", "setsid"}
WRITE_CALLS = {"_write_json_atomic", "remove", "replace", "rename", "rmtree",
               "copy", "copytree", "makedirs", "mkdir", "unlink", "post", "put",
               "delete", "Thread", "start", "run_in_executor", "write_text"}
FILE_CALLS = {"open", "read_text", "read_bytes", "write_text", "iterdir", "glob",
              "exists", "is_file", "is_dir", "stat", "listdir", "send_file",
              "json.load", "tarfile", "walk"}
NET_ROOTS = {"requests", "urllib", "httpx", "socket"}

mutable = set()
for node in tree.body:
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(
            node.value, (ast.Dict, ast.List, ast.Set)):
        for t in (node.targets if isinstance(node, ast.Assign) else [node.target]):
            if isinstance(t, ast.Name):
                mutable.add(t.id)

routes = []
for node in ast.walk(tree):
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        continue
    for dec in node.decorator_list:
        if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                and dec.func.attr == "route" and dec.args
                and isinstance(dec.args[0], ast.Constant)):
            continue
        methods = ["GET"]
        for kw in dec.keywords:
            if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                methods = [e.value for e in kw.value.elts if isinstance(e, ast.Constant)]
        routes.append((dec.args[0].value, sorted(set(methods)), node.name, node))


def closure(fn, depth=5):
    seen, q = set(), deque([(fn.name, 0)])
    sig = {"proc": set(), "write": set(), "file": set(), "net": set(),
           "reg": set(), "repo": set()}
    while q:
        name, d = q.popleft()
        node = defs.get(name)
        if node is None or name in seen or d > depth:
            continue
        seen.add(name)
        text = ast.get_source_segment(src, node) or ""
        for n in ast.walk(node):
            if isinstance(n, ast.Call):
                f = n.func
                attr = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else None)
                root = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else None
                if attr in PROC_CALLS:
                    sig["proc"].add(f"{root + '.' if root else ''}{attr}")
                if attr in WRITE_CALLS:
                    sig["write"].add(f"{root + '.' if root else ''}{attr}")
                if attr in FILE_CALLS:
                    sig["file"].add(attr)
                if root in NET_ROOTS:
                    sig["net"].add(f"{root}.{attr or ''}")
                if root in REPO_MODS:
                    sig["repo"].add(f"{root}.{attr}")
                if isinstance(f, ast.Name) and f.id in defs and f.id not in seen:
                    q.append((f.id, d + 1))
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id in mutable:
                sig["reg"].add(n.id)
    return sig, seen


rows = []
for path, methods, name, fn in routes:
    sig, seen = closure(fn)
    writes = any(m not in ("GET", "HEAD") for m in methods)
    if path in ANSWERED and not writes:
        b = "answered"
    elif "send_file" in sig["file"]:
        b = "static"
    elif writes:
        b = "control" if (sig["proc"] or sig["repo"] or sig["net"]
                          or any(w in sig["write"] for w in ("copy", "copytree", "rmtree", "post", "run", "Popen"))) \
            else "write_cfg"
    elif sig["proc"]:
        b = "proc_state"
    elif sig["net"]:
        b = "net_probe"
    elif sig["reg"] or sig["repo"]:
        b = "cached_read"
    elif sig["file"]:
        b = "file_read"
    else:
        b = "other"
    rows.append({"path": path, "methods": methods, "func": name, "bucket": b,
                 "reg": sorted(sig["reg"])[:8], "repo": sorted(sig["repo"])[:5],
                 "proc": sorted(sig["proc"])[:5], "file": sorted(sig["file"])[:5],
                 "net": sorted(sig["net"])[:3], "write": sorted(sig["write"])[:5],
                 "closure": len(seen),
                 "lines": len((ast.get_source_segment(src, fn) or "").splitlines())})

OUT.write_text(json.dumps(rows, indent=1))
gets = [r for r in rows if set(r["methods"]) <= {"GET", "HEAD"}]
c = Counter(r["bucket"] for r in rows)
cg = Counter(r["bucket"] for r in gets)
print(f"app.py routes={len(rows)}  GET-only={len(gets)}  write-capable={len(rows)-len(gets)}")
print("\nALL ROUTES      :", dict(c))
print("GET-ONLY ROUTES :", dict(cg))
for b in ("file_read", "cached_read", "net_probe", "proc_state", "static", "other"):
    sel = [r for r in gets if r["bucket"] == b]
    print(f"\n### GET {b} ({len(sel)})")
    for r in sorted(sel, key=lambda x: x["path"]):
        t = " ".join(f"{k}={','.join(r[k][:3])}" for k in ("reg", "repo", "proc", "net") if r[k])
        print(f"  {r['path']:<44} {r['func']:<28} {r['lines']:>4}L  {t[:96]}")
print(f"\n### POST write_cfg ({sum(1 for r in rows if r['bucket']=='write_cfg')})")
for r in sorted((r for r in rows if r["bucket"] == "write_cfg"), key=lambda x: x["path"]):
    print(f"  {r['path']:<44} {r['func']:<28} {r['lines']:>4}L  write={','.join(r['write'][:3])}")
