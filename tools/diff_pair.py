"""Where do the shell's and the backend's answers actually differ?

Prints a field-level diff for routes the wall probe flagged, so a difference that
is only 'the box moved between two fetches' can be told apart from a route the
shell answers with a different shape.
"""
import json
import os
import sys

import requests

SHELL = os.environ.get("SHELL_URL", "http://127.0.0.1:3000")
BACKEND = os.environ.get("BACKEND_URL", "http://127.0.0.1:9000")
PATHS = sys.argv[1:] or ["/api/gpu", "/api/system", "/api/hermes/profiles"]


def walk(a, b, path=""):
    """Yield (path, shell_value, backend_value) for the first divergent leaves."""
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a:
                yield (f"{path}.{k}", "<missing>", b[k])
            elif k not in b:
                yield (f"{path}.{k}", a[k], "<missing>")
            else:
                yield from walk(a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            yield (f"{path}[]len", len(a), len(b))
        for i, (x, y) in enumerate(zip(a, b)):
            yield from walk(x, y, f"{path}[{i}]")
    elif a != b:
        yield (path or "/", a, b)


for p in PATHS:
    a = requests.get(SHELL + p, timeout=30).json()
    b = requests.get(BACKEND + p, timeout=30).json()
    a2 = requests.get(SHELL + p, timeout=30).json()
    b2 = requests.get(BACKEND + p, timeout=30).json()
    print(f"== {p}")
    unstable_a = a != a2
    unstable_b = b != b2
    print(f"   shell self-refetch changed: {unstable_a} | backend self-refetch changed: {unstable_b}")
    diffs = list(walk(a, b))
    if not diffs:
        print("   (now identical)")
        continue
    for path, x, y in diffs[:12]:
        print(f"   {path}: shell={json.dumps(x)[:70]} backend={json.dumps(y)[:70]}")
    if len(diffs) > 12:
        print(f"   ... {len(diffs) - 12} more")
