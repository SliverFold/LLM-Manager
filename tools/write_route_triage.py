"""Classify every non-GET route in app.py by what its call closure touches.

The phase planner for the write port: a route whose closure only reads request
data and writes a config file is a file port the shell can answer today; one that
reaches subprocess/socket/threading/kill needs process machinery the shell does
not own yet (or stays relayed on purpose).

Transitive on module-level functions, and attribute calls (`subprocess.Popen`,
`os.kill`, `f.communicate`) are collected too — dropping those is what made the
first version of this script call every installer route 'pure'.
"""

import ast
import json
import sys

APP = sys.argv[1] if len(sys.argv) > 1 else "/home/j/wt-port/app.py"
tree = ast.parse(open(APP).read())
funcs = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

routes = {}
for node in tree.body:
    if not isinstance(node, ast.FunctionDef):
        continue
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "route":
            if d.args and isinstance(d.args[0], ast.Constant):
                methods = ["GET"]
                for kw in d.keywords:
                    if kw.arg == "methods" and isinstance(kw.value, ast.List):
                        methods = [e.value for e in kw.value.elts if isinstance(e, ast.Constant)]
                methods = [m for m in methods if m != "HEAD"]
                if [m for m in methods if m != "GET"]:
                    routes[node.name] = (d.args[0].value, methods)


def calls_of(fn):
    out = set()
    for c in ast.walk(fn):
        if not isinstance(c, ast.Call):
            continue
        f = c.func
        if isinstance(f, ast.Name):
            out.add(f.id)
        elif isinstance(f, ast.Attribute):
            root = f
            while isinstance(root, ast.Attribute):
                root = root.value
            base = root.id if isinstance(root, ast.Name) else "?"
            out.add(f"{base}.{f.attr}")
    return out


HEAVY = {
    "subprocess": "subprocess",
    "Popen": "subprocess",
    "os.system": "subprocess",
    "os.kill": "kill",
    "os.killpg": "kill",
    "requests": "network",
    "urlopen": "network",
    "socket": "network",
    "threading": "thread",
    "Thread": "thread",
    "signal": "signal",
    "shutil.rmtree": "delete-tree",
    "os.remove": "delete",
    "os.unlink": "delete",
    "Path.unlink": "delete",
}

def closure(name, seen_calls, seen_fns, depth=0):
    if name in seen_fns or depth > 12 or name not in funcs:
        return
    seen_fns.add(name)
    for c in calls_of(funcs[name]):
        seen_calls.add(c)
        base = c.split(".")[0]
        if base in funcs:
            closure(base, seen_calls, seen_fns, depth + 1)
        elif "." in c and c.split(".")[0] in ("subprocess", "os", "shutil", "requests", "socket", "threading"):
            # a module-level alias (run/check_output) reached through the module
            for sub in funcs.values():
                pass

rows = []
for fn, (path, methods) in routes.items():
    seen_calls, seen_fns = set(), set()
    closure(fn, seen_calls, seen_fns)
    tags = set()
    for c in seen_calls:
        if c in HEAVY:
            tags.add(HEAVY[c])
        elif c.endswith((".Popen", ".communicate", ".wait", ".run", ".system", ".kill", ".killpg")):
            tags.add("subprocess")
    files = sorted(c for c in seen_calls if c.startswith("save_") or c in {"_write_json_atomic", "open", "json.dump"})
    rows.append({"path": path, "methods": methods, "handler": fn,
                 "tags": sorted(tags), "file_writes": files, "closure_fns": len(seen_fns)})

pure = [r for r in rows if not r["tags"]]
heavy = [r for r in rows if r["tags"]]
print(f"non-GET routes: {len(rows)}   pure file/config: {len(pure)}   heavy: {len(heavy)}")
print("\n--- PURE (candidate for the shell to answer) ---")
for r in sorted(pure, key=lambda r: r["path"]):
    print(f"  {'|'.join(r['methods']):7} {r['path']:48} {r['handler']}")
print("\n--- HEAVY (tag = why) ---")
for r in sorted(heavy, key=lambda r: r["path"]):
    print(f"  {'|'.join(r['methods']):7} {r['path']:48} {r['handler']:34} {','.join(r['tags'])}")
# The snapshot lives with the ledger, not in the repo root: it is generated
# output, and `docs/route_ledger.md` is the file a person reads next to it.
import os
out = os.path.join(APP.rsplit("/", 1)[0], "docs")
json.dump({"pure": pure, "heavy": heavy}, open(os.path.join(out, "write_classes.json"), "w"), indent=1)
