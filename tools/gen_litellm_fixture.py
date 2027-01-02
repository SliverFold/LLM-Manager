#!/usr/bin/env python3
"""Generate tests/fixtures/litellm_router.json — the oracle for the shell's
LiteLLM route-table port (P.2).

The Rust shell has to build the SAME model_list the Flask app builds, because
`_litellm_sync_routes` decides whether to bounce a live gateway from
sha256(rendered config.yaml). So the fixture is produced by calling the REAL
app.py helpers with synthetic live state monkeypatched in, and recording both
the input and the exact yaml text. The Rust test feeds the same input to the
shell's implementation and compares bytes.

Why synthetic state instead of the live box: a fixture is deterministic (no
dependency on which cards happen to be running at test time) and can hold the
collision cases the live box never shows at once -- an alias that clashes with a
cloud route, a card whose readable name equals another card's internal name, a
service with no port.

Regenerate after ANY change to _litellm_router_config / _litellm_router_yaml:
    .venv/bin/python tools/gen_litellm_fixture.py
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("MANAGER_DISABLE_THREADS", "1")

import app  # noqa: E402

MASTER = "sk-mgr-fixture0000"


def svc(key, *, name=None, model=None, port=0, api_key=None, gateway_name=None,
        loader="", model_file="", model_path=""):
    """One SERVICES entry, in the shape app.py actually reads."""
    s = {"loader": loader, "model_file": model_file}
    if name is not None:
        s["name"] = name
    if model is not None:
        s["model"] = model
    if api_key is not None:
        s["api_key"] = api_key
    if gateway_name is not None:
        s["gateway_name"] = gateway_name
    if model_path:
        s["default_params"] = {"port": port, "model_path": model_path}
    elif port:
        s["port"] = port
    return s


def case(name, services, cloud, served, listening):
    """Record one input -> expected (yaml, summary) pair."""
    app.SERVICES.clear()
    app.SERVICES.update(services)
    app._cloud_load = lambda: dict(cloud)
    app._litellm_served_models = lambda port, api_key="": list(served.get(str(port), []))
    app._litellm_master_key = lambda d: MASTER
    app.installer._port_listening = lambda port, ttl=0: port in listening

    d = Path("/tmp/manager-fixture-litellm")
    text, summary, err = app._litellm_router_yaml(d)
    return {
        "name": name,
        "services": services,
        "cloud": cloud,
        "served": served,
        "listening": sorted(listening),
        "master_key": MASTER,
        "yaml": text,
        "error": err,
        "summary": summary,
    }


CASES = []

# 1. Nothing to route: a proxy with no models cannot be started or reloaded, so
#    the app answers an error and the sync leaves the gateway alone.
CASES.append(case("nothing_running", {}, {}, {}, set()))

# 2. One running card, no cloud: no router_settings/fallbacks block at all.
CASES.append(case("one_local",
                  {"strata": svc("strata", name="Strata", model="Qwen3.8 IQ3_S", port=8000)},
                  {}, {"8000": ["qwen3.8-iq3.gguf"]}, {8000}))

# 3. Two cards + one cloud endpoint: every local route gets a fallback list.
CASES.append(case("local_and_cloud",
                  {"big": svc("big", model="Qwen A", port=8000, loader="vllm"),
                   "lmstudio": svc("lmstudio", model="Qwen B", port=8080)},
                  {"c-one": {"name": "Work OpenAI", "base_url": "https://api.openai.com/v1",
                             "api_key": "sk-work", "model": "gpt-x", "added": 1767000000.5}},
                  {"8000": ["qwen-a"], "8080": []}, {8000, 8080}))

# 4. Anthropic cloud route: the SDK wants the bare host, so /v1 comes off.
CASES.append(case("anthropic_cloud",
                  {},
                  {"c-two": {"name": "Claude", "base_url": "https://api.anthropic.com/v1",
                             "api_key": "sk-ant", "model": "claude-x"}},
                  {}, set()))

# 5. A card with no cloud and no advertised ids: the model string, then the key,
#    is what lands in `openai/<...>`.
CASES.append(case("no_served_ids",
                  {"tiny": svc("tiny", model="Small Model IQ3", port=8090)},
                  {}, {}, {8090}))

# 6. Readable aliases: set a gateway_name, and the same card appears twice (the
#    internal svc-<key> AND the slug). A slug KEEPS the quant token.
CASES.append(case("alias_added",
                  {"strata": svc("strata", model="Qwen3.8-Flash-Next IQ3_S", port=8000,
                                 gateway_name="Qwen3.8 Flash Next IQ3_S")},
                  {}, {"8000": ["served-id"]}, {8000}))

# 7. Aliases never shadow: clash with another card's internal name, with a cloud
#    route, and between two aliases of their own. Insertion order decides.
CASES.append(case("alias_collisions",
                  {"one": svc("one", model="M One", port=8000, gateway_name="svc-two"),
                   "two": svc("two", model="M Two", port=8080, gateway_name="same-name"),
                   "three": svc("three", model="M Three", port=8090,
                                gateway_name="same-name")},
                  {"c-x": {"name": "Cloud X", "base_url": "https://api.openai.com/v1",
                           "api_key": "k", "model": "svc-two"}},
                  {"8000": [], "8080": [], "8090": []}, {8000, 8080, 8090}))

# 8. Port states: a card with no port at all, and a card whose port is saved but
#    not listening, are both absent from the table.
CASES.append(case("ports_absent",
                  {"noprt": svc("noprt", model="No Port"),
                   "stopped": svc("stopped", model="Stopped Card", port=8085),
                   "up": svc("up", model="Up Card", port=8086)},
                  {}, {"8085": ["ignored"], "8086": ["up-id"]}, {8086}))

# 9. Scalars PyYAML will not write plain: a model string with ': ', a numeric
#    api key, an empty api key, a leading '#', non-ASCII, and a name whose slug
#    collapses punctuation.
CASES.append(case("nasty_scalars",
                  {"odd": svc("odd", name="Odd: card", model="a: b #c 模型 IQ3_S", port=8000,
                              api_key="007"),
                   "blank": svc("blank", model="ok", port=8001, api_key=""),
                   "hash": svc("hash", model="#leading", port=8002, api_key=None)},
                  {"c-n": {"name": "", "base_url": "https://x.example/v1",
                           "api_key": "", "model": "007"}},
                  {"8000": ["id: with colon"], "8001": [], "8002": []},
                  {8000, 8001, 8002}))

# 10. Cloud route with no model string is skipped entirely; a blank base_url
#     still yields a route (the app only strips/normalses it).
CASES.append(case("cloud_modelless",
                  {},
                  {"c-blank": {"name": "Blank", "base_url": "", "api_key": "k", "model": ""},
                   "c-ok": {"name": "Ok", "base_url": "http://127.0.0.1:9999/v1",
                            "api_key": "k2", "model": "local-cloud"}},
                  {}, set()))

# 11. Long scalars: a 138-column model line and a value with break points, so
#     the emitter's fold rules are exercised with REAL table shapes.
CASES.append(case("long_scalars",
                  {"long": svc("long", model="openai/" + "x" * 120, port=8000),
                   "words": svc("words", model="模型 " + "词 " * 30, port=8001)},
                  {}, {"8000": [], "8001": []}, {8000, 8001}))

out = ROOT / "tests" / "fixtures" / "litellm_router.json"
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps(CASES, indent=1, ensure_ascii=False, sort_keys=False) + "\n")
print(f"wrote {out} ({len(CASES)} cases, {out.stat().st_size} bytes)")
for c in CASES:
    print(f"  {c['name']:20s} yaml={'yes' if c['yaml'] else 'err'} "
          f"local={len((c['summary'] or {}).get('local', []))} "
          f"cloud={len((c['summary'] or {}).get('cloud', []))}")
