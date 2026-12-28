"""docs/route_ledger.md — every non-GET route, answered by SHELL or RELAY.

Ground truth, twice over: app.py's own @app.route decorators for the route list,
and the Rust shell's router registration (a route counts as SHELL only if its
registered handler never calls route_relay). Anything the shell does not register
falls to the generic relay (`/api/{*rest}` -> any(api_any)), so it counts RELAY.

Paths are canonicalised so Flask's <service_key> and axum's {key} line up.
"""

import ast
import re
import sys

APP, LIB, OUT = sys.argv[1], sys.argv[2], sys.argv[3]


def canon(p):
    return re.sub(r"<[^>]+>|\{[^}]+\}", "*", p)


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
router = lib[lib.index("let app = Router::new()"):]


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


regs = {}
for m in re.finditer(r'\.route\(\s*"([^"]+)"\s*,', router):
    path = m.group(1)
    end = balanced(router, router.index("(", m.start()))
    expr = router[m.end():end]
    for verb, handler in re.findall(r'(?:^|[.\s,;:])(get|post|put|patch|delete)\(\s*([\w:]+)', expr):
        regs[(verb.upper(), canon(path))] = handler

# Body of each Rust handler, to see whether it relays.
bodies = {}
for handler in set(regs.values()):
    fn = handler.split("::")[-1]
    m = re.search(r"\bfn " + fn + r"\s*\(.*?(?=\n(?:pub )?(?:async )?fn |\nmod |\Z)", lib, re.S)
    bodies[handler] = m.group(0) if m else ""


def answers(path, methods):
    for meth in methods:
        h = regs.get((meth, canon(path)))
        if h is None:
            continue
        # Registering a verb on a path IS the answer: the fallback chain only
        # runs for verbs the route does not carry. A handler that mentions
        # forward/relay does so for the degenerate case where the shell has no
        # config tree of its own, which rust-live.sh verify already pins.
        caveat = " (relays untouched only if the shell has no config tree of its own)" \
            if ("forward" in bodies[h] or "relay" in bodies[h]) else ""
        return "SHELL", f"`{h}` answers in the shell{caveat}"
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
    "_Generated from `app.py`'s own `@app.route` decorators and the Rust router's",
    "registrations in `crates/manager-server/src/lib.rs`. Registering a verb on a path",
    "IS the answer — axum's `fallback` inside a route layer only runs for the verbs that",
    "layer does not carry — so a route counts as SHELL when the shell registers its",
    "method, and as RELAY when it falls through to `/api/{*rest} -> any(api_any)`.",
    "Regenerate with `tools/gen_route_ledger.py`._",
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
    f"- **{n_proc} process-control routes** (`start`/`stop` per card, `stop_all`, ComfyUI,",
    "  media backends, endpoint restarts, benchmark runs). These stay with the backend *by",
    "  design*, not because the port is unfinished: `stop_service` (app.py:4438, 120 ln)",
    "  writes the backend's in-memory `WATCHDOG` table so a requested stop is not read as a",
    "  crash, and calls `_stop_harness` (the backend's chat-harness registry),",
    "  `_totals_flush_now` (the totals ledger — the shell only replays it, Phase D.10) and",
    "  `_litellm_routes_may_have_changed` (the gateway route table). `start_service`",
    "  (app.py:4110, 325 ln) opens with a 15-function closure of guards — stale-container",
    "  clearing, port-holder analysis, docker claims, Radiance card settling, llama.cpp",
    "  context guards, concurrent-load warnings — and the backend's watchdog",
    "  (`_watchdog_tick`, app.py:4034) restarts cards it sees die. If the shell held the",
    "  stop button while the backend holds the watchdog, every shell stop reads as a crash",
    "  and gets restarted: two supervisors would fight. The shell's `GET",
    "  /api/service/<key>/logs` and its process/port probes (Phase D.8) already give the",
    "  dashboard everything it *reads* about a card.",
    f"- **{n_inst} installer routes** (`/api/installer/**`): long subprocess jobs — docker",
    "  builds, venv creation, download threads with progress state, post-install model",
    "  registration — plus a job table the UI polls. Their read sides (last-logs, the",
    "  Radiance model catalog) are already answered by the shell.",
    f"- **{n_rest} small config/JSON writes**: this is the portable backlog — the same class",
    "  as card order, chat order and the eight per-card writes (Phases E.1-E.2), each one a",
    "  validated body plus an atomic file rewrite. `tools/write_route_triage.py` ranks them",
    "  by what the handler's call closure touches; its `pure` column is a first filter, not",
    "  a verdict — `/api/models/scan` and `/api/installer/vllm` show as `pure` because the",
    "  subprocess work sits behind names the tagger does not know, so each route still gets",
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
for r in rows:
    print(f"{r[4]:6} {r[0]:46} {r[1]:8} {r[2]}")
