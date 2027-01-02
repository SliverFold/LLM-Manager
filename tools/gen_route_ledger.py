"""docs/route_ledger.md — every non-GET route, answered by SHELL or RELAY.

Ground truth, twice over: app.py's own @app.route decorators for the route list,
and the Rust shell's router registration. Anything the shell does not register
falls to the generic relay (`/api/{*rest}` -> any(api_any)), so it counts RELAY.

Registration is collected from EVERY file in the crate's src dir, because a
module may build its own Router and lib.rs mounts it with
`.nest("/prefix", module::routes())` — the gallery family counted as RELAY for
exactly that reason (its seven routes live in gallery.rs, mounted at
/api/media/gallery). A ledger that misses an answered route sends the next phase
off to re-port code that already runs.

Paths are canonicalised so Flask's <service_key> and axum's {key} line up.

usage: gen_route_ledger.py <app.py> <lib.rs> <out.md>
"""

import ast
import glob
import os
import re
import sys

APP, LIB, OUT = sys.argv[1], sys.argv[2], sys.argv[3]
SRC_DIR = os.path.dirname(LIB)


def canon(p):
    return re.sub(r"<[^>]+>|\{[^}]+\}", "*", p)


def balanced(s, i):
    """s[i] == '(' -> index just past its match."""
    depth = 0
    for j in range(i, len(s)):
        if s[j] == "(":
            depth += 1
        elif s[j] == ")":
            depth -= 1
            if depth == 0:
                return j + 1
    return len(s)


VERB_RE = re.compile(r"(?:^|[.\s,;:])(get|post|put|patch|delete)\(\s*([\w:]+)")


def registrations(text):
    """(path, verb, handler) for every `.route("<path>", <expr>)` in `text`."""
    out = []
    for m in re.finditer(r'\.route\(\s*"([^"]+)"\s*,', text):
        end = balanced(text, text.index("(", m.start()))
        for verb, handler in VERB_RE.findall(text[m.end():end]):
            out.append((m.group(1), verb.upper(), handler))
    return out


tree = ast.parse(open(APP).read())
routes = {}
for node in tree.body:
    if not isinstance(node, ast.FunctionDef):
        continue
    for d in node.decorator_list:
        if isinstance(d, ast.Call) and getattr(d.func, "attr", "") == "route":
            if not (d.args and isinstance(d.args[0], ast.Constant)):
                continue
            methods = ["GET"]
            for kw in d.keywords:
                if kw.arg == "methods" and isinstance(kw.value, ast.List):
                    methods = [e.value for e in kw.value.elts if isinstance(e, ast.Constant)]
            methods = [m for m in methods if m not in ("HEAD", "GET")]
            if methods:
                routes[d.args[0].value] = (node.name, methods, node.end_lineno - node.lineno)

lib = open(LIB).read()
files = {os.path.basename(f): open(f).read() for f in glob.glob(os.path.join(SRC_DIR, "*.rs"))}

# A module that builds its own Router is mounted by lib.rs with .nest():
# its paths are relative to that prefix.
nests = {}
for m in re.finditer(r'\.nest\(\s*"([^"]+)"\s*,\s*(\w+)::routes\(\)', lib):
    nests.setdefault(m.group(2), []).append(m.group(1))

regs = {}
for fname, text in files.items():
    mod = fname[:-3]
    scoped = []
    if fname == os.path.basename(LIB):
        scoped = registrations(text)
    else:
        for prefix in nests.get(mod, []):
            for path, verb, handler in registrations(text):
                tail = "" if path == "/" else "/" + path.lstrip("/")
                scoped.append((prefix.rstrip("/") + tail, verb, handler))
    for path, verb, handler in scoped:
        regs[(verb, canon(path))] = handler

# Body of each Rust handler, searched across the whole crate.
bodies = {}
for handler in set(regs.values()):
    fn = handler.split("::")[-1]
    for text in files.values():
        m = re.search(r"\bfn " + fn + r"\s*\(.*?(?=\n(?:pub )?(?:async )?fn |\nmod |\Z)", text, re.S)
        if m:
            bodies[handler] = m.group(0)
            break
    bodies.setdefault(handler, "")


# RELAY because Flask owns the state behind them, and the SHELL is the caller:
# these are the bells the shell rings in the backend when it answers a card Stop
# (the chat-harness registry lives in app.py; so does the debounced gateway-route
# resync). They are not unfinished porting — do not flip them.
BY_DESIGN_RELAY = {
    "/api/service/<service_key>/stop-harness":
        "loopback-only by design — the shell calls it so app.py can stop the chat "
        "harness processes it launched",
    "/api/gateway/routes-changed":
        "loopback-only by design — the shell calls it to debounce app.py's gateway "
        "route-table resync",
}


def answers(path, methods):
    for meth in methods:
        h = regs.get((meth, canon(path)))
        if h is None:
            continue
        # Registering a verb on a path IS the answer: the fallback chain only
        # runs for verbs the route does not carry. A handler that mentions
        # forward/relay does so for the degenerate case where the shell has no
        # config tree of its own, which rust-live.sh verify already pins.
        # Only an ACTUAL relay call counts — the word appears in plenty of
        # handler comments, and a caveat on every row hides the ones that matter.
        caveat = " (falls back to the backend only if the shell has no config tree of its own)" \
            if re.search(r"\.(?:relay|forward(?:_or(?:_async)?)?)\s*\(", bodies[h]) else ""
        return "SHELL", f"`{h}` answers in the shell{caveat}"
    # Two routes are RELAY on purpose, not pending work: they exist so the SHELL
    # can ring a bell inside Flask (the chat-harness registry, the debounced
    # gateway-route resync). Porting them would break the split, so the ledger
    # says who calls them instead of implying they are unfinished.
    if path in BY_DESIGN_RELAY:
        return "RELAY", BY_DESIGN_RELAY[path]
    return "RELAY", "not registered — the generic relay answers"


rows = []
for path, (handler, methods, span) in sorted(routes.items()):
    kind, why = answers(path, methods)
    rows.append((path, "|".join(methods), handler, span, kind, why))

shell = sum(1 for r in rows if r[4] == "SHELL")
relay = sum(1 for r in rows if r[4] == "RELAY")

lines = [
    "# Write-route ledger — who answers every non-GET route",
    "",
    "_Generated from `app.py`'s own `@app.route` decorators and every `.route(...)`",
    "registration in `crates/manager-server/src/*.rs`, including a router a module builds",
    "for itself and `lib.rs` mounts with `.nest(prefix, module::routes())`. Registering a",
    "verb on a path IS the answer — axum's `fallback` inside a route layer only runs for",
    "the verbs that layer does not carry — so a route counts as SHELL when the shell",
    "registers its method, and as RELAY when it falls through to",
    "`/api/{*rest} -> any(api_any)`. Regenerate with `tools/gen_route_ledger.py`._",
    "",
    f"**{shell} answered by the shell · {relay} relayed to the Python backend · {len(rows)} non-GET routes**",
    "",
    "| route | app.py handler | body | answers | why |",
    "|---|---|---|---|---|",
]
for path, meth, handler, span, kind, why in rows:
    lines.append(f"| `{path}` {meth} | `{handler}` | {span} ln | {kind} | {why} |")

# --- category counts, straight from the rows -------------------------------
PROC = {"/api/service/<service_key>/start", "/api/service/<service_key>/stop",
        "/api/stop_all", "/api/comfyui/start", "/api/comfyui/stop",
        "/api/media/backend/start", "/api/media/backend/stop",
        "/api/media/paiton/start", "/api/media/radiance/start", "/api/media/stop",
        "/api/installer/paiton/restart", "/api/installer/paiton/stop",
        "/api/installer/paiton/update", "/api/installer/paiton/uninstall",
        "/api/installer/radiance/uninstall", "/api/installer/gateway/restart",
        "/api/manager/restart", "/api/benchmarks/run", "/api/models/scan"}
rel = [r for r in rows if r[4] == "RELAY"]
n_proc = sum(1 for r in rel if r[0] in PROC)
n_inst = sum(1 for r in rel if r[0].startswith("/api/installer/") and r[0] not in PROC)
n_rest = len(rel) - n_proc - n_inst
lines += [
    "",
    "## What the relayed routes are",
    "",
    f"- **{n_proc} process-control routes** (per-card `start`/`stop`, `stop_all`, ComfyUI,",
    "  media backends, endpoint restarts, benchmark runs). Today these need the backend's",
    "  in-process state: `stop_service` (app.py:4438) writes the in-memory `WATCHDOG` table",
    "  so a requested stop is not read as a crash, and reaches `_stop_harness` (the chat-",
    "  harness registry), `_totals_flush_now` (the totals ledger) and",
    "  `_litellm_routes_may_have_changed` (the gateway route table), while",
    "  `_watchdog_tick` (app.py:4034) restarts cards it sees die. Two supervisors would",
    "  fight, so the rule was never \"processes are impossible\" — it was one supervisor per",
    "  card. The watchdog is shell-owned (F.2) and card start/stop is on the list now.",
    f"- **{n_inst} installer routes** (`/api/installer/**`): long subprocess jobs — docker",
    "  builds, venv creation, download threads with progress state, post-install model",
    "  registration — plus a job table the UI polls. Their read sides (last-logs, the",
    "  Radiance model catalog, status snapshots) are already answered by the shell, and so",
    "  is the install/update job engine itself (P.3, `MANAGER_JOBS_OWNER=shell`: the ledger,",
    "  worker, argv and cancel live in `installer_jobs.rs`, and the shell merges the",
    "  backend's remaining families — model downloads, benchmark runs, update-all — into",
    "  the job list and relays their cancels). What is left relayed is those other families.",
    f"- **{n_rest} small config/JSON writes**: the portable backlog — each one a validated",
    "  body plus an atomic file rewrite, or a CLI subprocess whose sibling routes the shell",
    "  already runs. `tools/write_route_triage.py` ranks them by what the handler's call",
    "  closure touches; its `pure` column is a first filter, not a verdict —",
    "  `/api/models/scan` and `/api/installer/vllm` read as `pure` because the subprocess",
    "  work sits behind names the tagger does not know, so each route still gets its body",
    "  read before it is ported.",
    "",
    "## How to regenerate",
    "",
    "```",
    "python3 tools/gen_route_ledger.py app.py crates/manager-server/src/lib.rs \\",
    "        docs/route_ledger.md",
    "```",
]
open(OUT, "w").write("\n".join(lines) + "\n")
print(f"{len(rows)} routes · SHELL {shell} · RELAY {relay}")
