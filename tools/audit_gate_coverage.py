#!/usr/bin/env python3
"""Which routes does the shell answer, and does each one ask the gate?

The front door moved to the Rust shell on 2027-01-01. app.py's `_security_gate`
is a `before_request` hook: it runs for **every** /api/ path, so as long as a
route was relayed it was gated for free. The moment a route is answered from the
shell's own state, that free gate disappears — and the handler has to call the
gate itself. This script is the audit that found eleven such routes on
2027-01-02 (plan §8.1); run it before flipping any ledger SHELL row.

    python3 tools/audit_gate_coverage.py

Exit code 1 when a locally answered route has no path to a gate call.
"""

import os
import re
import sys

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "crates", "manager-server", "src")

# Anything that reaches one of these has asked the backend (or, for the
# exempt paths below, correctly has not).
GATE_TOKENS = (
    "serve_local_write", "serve_local_gated", "serve_local_read", "serve_local(",
    "gate_local_answer", "gate_shell_answer", "wall::probe", "front_deny",
    "deny_when_backend_down", "probe_and_local_only", "deny_unpaired_local_write",
    "local_gated_choice", "write_choice", "relay_or_stale",
    # Some modules run the probe by hand (autostart::refusal); what matters is
    # that the handler asks /api/authorize before it answers or writes.
    "/api/authorize",
)

# app.py exempts these from the token wall; the shell must not gate them either.
EXEMPT = ("/api/auth/status", "/api/fs/", "/.shell")

# A body that only ever hands the request to the backend needs no gate: app.py's
# before_request runs on the far side. Relay names are matched, not guessed.
RELAY_ONLY = ("relay_untouched", "relay_whole", "api_any")

METHOD_RE = re.compile(r'\b(?:axum::routing::)?(get|post|put|delete|any)\(\s*([A-Za-z_:][A-Za-z0-9_:]*)\s*\)')


def route_entries(lib):
    """(path, method, handler) for every method registered on every path.

    A path can carry several methods (`get(a).post(b)`), so each .route(...)
    block is parsed as a whole rather than by one regex over the file.
    """
    out = []
    for m in re.finditer(r'\.route\(\s*"([^"]+)"', lib):
        path = m.group(1)
        # Balanced parens from the `.route(` that matched, then scan the whole
        # argument list — starting at the first `(` after the path would land
        # *inside* get(...) and lose it.
        depth, k = 0, lib.index("(", m.start())
        while k < len(lib):
            if lib[k] == "(":
                depth += 1
            elif lib[k] == ")":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        block = lib[m.end():k]
        for mm in METHOD_RE.finditer(block):
            out.append((path, mm.group(1), mm.group(2)))
    return out


def fn_bodies(text):
    """name -> body, for every fn in one file (brace matching)."""
    out = {}
    for m in re.finditer(r'(?:pub\s+)?(?:pub\(crate\)\s+)?(?:async\s+)?fn\s+([A-Za-z0-9_]+)\s*\(', text):
        name, j = m.group(1), text.find("{", m.end())
        if j < 0:
            continue
        depth = 0
        for k in range(j, len(text)):
            if text[k] == "{":
                depth += 1
            elif text[k] == "}":
                depth -= 1
                if depth == 0:
                    out.setdefault(name, text[j:k + 1])
                    break
    return out


def reaches_gate(body, fns, seen, depth=0):
    """Follow calls through the whole crate: handlers reach the gate through
    module-local helpers (serve_local) and crate helpers (wall::serve_local_*),
    and a wrapper that lives in another file still gates."""
    if any(t in body for t in GATE_TOKENS):
        return True
    if depth >= 4:  # handler -> wrapper -> wrapper is the real shape
        return False
    for callee in set(re.findall(r'\b([a-z_][a-z0-9_]*)\(', body)):
        if callee in seen or callee not in fns:
            continue
        if reaches_gate(fns[callee], fns, seen | {callee}, depth + 1):
            return True
    return False


def main():
    lib = open(os.path.join(SRC, "lib.rs")).read()
    routes = route_entries(lib)

    # One map for the whole crate: helpers cross module boundaries constantly.
    all_fns = {}
    for name in sorted(os.listdir(SRC)):
        if name.endswith(".rs"):
            for fn_name, body in fn_bodies(open(os.path.join(SRC, name)).read()).items():
                all_fns.setdefault(fn_name, body)

    # Per-module bodies win over the crate-wide map: `handle_get` exists in a
    # dozen modules, and the wrong body would silently pass or fail the audit.
    mod_fns = {}
    for name in sorted(os.listdir(SRC)):
        if name.endswith(".rs"):
            mod_fns[name[:-3]] = fn_bodies(open(os.path.join(SRC, name)).read())

    missing = []
    for path, method, handler in routes:
        if any(e in path for e in EXEMPT):
            continue
        mod, _, fn = handler.partition("::")
        if not fn:
            fn, mod = handler, None
        body = (mod_fns.get(mod, {}) if mod else {}).get(fn) or all_fns.get(fn)
        if body is None:
            missing.append((path, method, handler, "handler fn not found"))
        elif any(r in body for r in RELAY_ONLY) and "json_status(" not in body \
                and "ApiResponse" not in body and "respond(" not in body:
            continue  # pure relay: the backend's own gate answers for it
        elif not reaches_gate(body, all_fns, {fn}):
            missing.append((path, method, handler, "no gate call in the call graph"))

    print(f"{len(routes)} routes registered in the shell; "
          f"{len(missing)} with no path to a gate call")
    for path, method, handler, why in missing:
        print(f"  {method.upper():7s} {path:45s} {handler}  ({why})")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
