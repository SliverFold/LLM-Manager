"""D.8 parity: the service-status read behind `GET /api/services`.

This is the route the console is built on, and the first one the Rust shell
answers from *live machine state* rather than from settings files: the process
table, `/proc`, docker, AMD's per-process VRAM, port listeners, and a probe of
each running engine. What can be read from the config dir still comes from there
(cards, launch params, watchdog config, the metrics-shim toggle); what cannot is
probed the way app.py probes it — see `crates/manager-server/src/services.rs`,
`live_ctx.rs` and `procs.rs`.

The oracle is app.py itself, lifted by AST with its module-level dependencies
resolved, with only the runtime *state* injected (SERVICES, SETTINGS) so the
lifted code cannot touch a real config dir. `loaders/strata.prepare_phase` is
imported for real, so the download-phase card is checked against the Python that
actually produces it. A renamed or moved helper in app.py fails the lift loudly
instead of quietly testing a stale copy.

Two comparisons:

  * fixture side — a canned engine server on loopback, a live process whose
    argv[0] matches a process pattern, and cards that are running, stopped,
    container-missing, badly configured, or mid-download. The shell's bytes must
    equal Flask's bytes of the oracle's payload once the five fields that are a
    measurement of the moment (`cpu_percent`, `memory_mb`, `gpu_memory_mb`,
    `uptime`, `uptime_seconds`) are taken from the shell. Everything else —
    including key order — is byte-identical.

  * real-machine side — the shell answering for this machine's own config dir
    versus the live Flask backend on 127.0.0.1:9000. Same cards, same status,
    same pid, same shim toggle. Timings may differ; identity may not.

Run `pytest -k real_machine -q` to include the live-backend half.
"""

import ast
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

requests = pytest.importorskip("requests")

from test_shell_parity_logs import (  # noqa: E402
    BACKEND,
    REPO,
    REAL_CONFIG_DIR,
    Shell,
    envelope,
    free_port,
)

# A process whose argv[0] no real service uses, so the pattern match is ours.
PNAME = "mmgr-parity-engine"
MODEL_COUNT_BODY = json.dumps(
    {"object": "list", "data": [{"id": "M", "object": "model", "max_model_len": 8192}]}
)
# The fields that measure "right now": both sides are honest, and neither can
# equal the other by construction.
DRIFT_KEYS = ("cpu_percent", "memory_mb", "gpu_memory_mb", "uptime", "uptime_seconds")


class EngineHandler(BaseHTTPRequestHandler):
    """A stand-in engine: healthy, serving one model, and asking for a key."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.startswith("/health"):
            self._send(200, json.dumps({"status": "ok"}))
        elif self.path.startswith("/v1/models"):
            if self.headers.get("authorization", "") != "Bearer sk-test":
                # A key-less probe must not be counted as this card's models.
                self._send(401, json.dumps({"error": "no key"}))
            else:
                self._send(200, MODEL_COUNT_BODY)
        else:
            self._send(404, "{}")

    def _send(self, status, body):
        raw = body.encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def cards_fixture(engine_port: int, dead_port: int, log_path: str) -> dict:
    """One card per shape the route has to handle."""
    return {
        "fake": {
            "name": "Fake Engine",
            "port": engine_port,
            "process_pattern": PNAME,
            "api_key": "sk-test",
            "model": "M-7B",
            "default_params": {"port": engine_port, "gpus": [0], "context": 4096},
        },
        # A pattern that matches nothing: the honest "stopped" answer, with a
        # port nobody is listening on.
        "gone": {
            "name": "Gone Engine",
            "port": dead_port,
            "process_pattern": "mmgr-parity-nothing-here",
            "default_params": {},
        },
        "dock": {
            "name": "Docker Card",
            "port": engine_port,
            "container_name": "mmgr-parity-no-such-container",
            "default_params": {"port": engine_port, "gpus": [0]},
        },
        "bad": {"name": "Bad Card", "port": engine_port, "default_params": {}},
        # The flag path of `_shim_enabled_for`: an explicit false on a card the
        # loader default would have turned on.
        "shim": {
            "name": "No Shim",
            "loader": "ollama",
            "metrics_shim": False,
            "port": dead_port,
            "process_pattern": "mmgr-parity-nothing-here",
            "default_params": {},
        },
        "strat": {
            "name": "Strata Card",
            "loader": "strata",
            # Its own port stays unlisted: that is what lets a phase show.
            "port": dead_port + 1,
            "process_pattern": PNAME,
            "log_file": log_path,
            "model": "Strata-9B",
            "default_params": {"port": dead_port + 1, "gpus": [0]},
        },
    }


# ---------------------------------------------------------------- oracle ----

def _lift_app(entries: list, inject: dict) -> dict:
    """app.py's `entries` plus every module-level name they use, as a namespace.

    Route decorators are stripped (there is no Flask app here) and `jsonify` is
    the identity so the payload can be compared with Flask's own bytes. Anything
    in `inject` counts as provided state instead of being executed from app.py —
    that is how SERVICES/SETTINGS get swapped so the lifted code never reads a
    real config dir.
    """
    tree = ast.parse(pathlib.Path(REPO, "app.py").read_text(encoding="utf-8"))
    defs, assigns = {}, {}
    for index, node in enumerate(tree.body):
        if isinstance(node, ast.FunctionDef):
            defs.setdefault(node.name, (index, node))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigns.setdefault(target.id, (index, node))

    known = set(defs) | set(assigns)
    queue, chosen = list(entries), {}
    while queue:
        name = queue.pop(0)
        if name in chosen or name in inject or name not in known:
            continue
        index, node = defs.get(name) or assigns.get(name)
        if isinstance(node, ast.FunctionDef):
            # Route decorators are the Flask wiring, not part of the rule; drop
            # them before resolving so `app` never looks like a dependency.
            node.decorator_list = []
        chosen[name] = (index, node)
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                queue.append(sub.id)

    body = [node for _, node in sorted(chosen.values())]

    ns = {
        "json": json,
        "os": os,
        "sys": sys,
        "re": __import__("re"),
        "time": time,
        "socket": __import__("socket"),
        "threading": threading,
        "subprocess": subprocess,
        "pathlib": pathlib,
        "Path": pathlib.Path,
        "requests": requests,
        "jsonify": lambda payload: payload,
    }
    sys.path.insert(0, str(REPO))
    import platform_compat as pc  # the same helper module app.py imports

    ns["pc"] = pc
    ns["installer"] = _installer_seam()
    ns.update(inject)
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])),
            "<app.py services lift>",
            "exec",
        ),
        ns,
    )
    return ns


def _lift_from(path, entries, inject, extra):
    """`entries` from a module by AST, with its module-level state pulled along.

    Route decorators are dropped (no Flask app here) and names in `inject` count
    as provided state instead of being executed from the file — that is how
    SERVICES/SETTINGS get swapped, so the lift never reads a real config dir.
    Whatever the file reaches for that is neither here nor there surfaces as a
    NameError at call time, which `services_py` turns into a pointed failure.
    """
    tree = ast.parse(pathlib.Path(path).read_text(encoding="utf-8"))
    defs, assigns = {}, {}
    for index, node in enumerate(tree.body):
        if isinstance(node, ast.FunctionDef):
            defs.setdefault(node.name, (index, node))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigns.setdefault(target.id, (index, node))

    known = set(defs) | set(assigns)
    queue, chosen = list(entries), {}
    while queue:
        name = queue.pop(0)
        if name in chosen or name in inject or name not in known:
            continue
        index, node = defs.get(name) or assigns.get(name)
        if isinstance(node, ast.FunctionDef):
            # Route decorators are the Flask wiring, not part of the rule; drop
            # them before resolving so `app` never looks like a dependency.
            node.decorator_list = []
        chosen[name] = (index, node)
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                queue.append(sub.id)

    ns = {
        "json": json,
        "os": os,
        "sys": sys,
        "re": __import__("re"),
        "time": time,
        "socket": __import__("socket"),
        "threading": threading,
        "subprocess": subprocess,
        "pathlib": pathlib,
        "Path": pathlib.Path,
        "requests": requests,
        "jsonify": lambda payload: payload,
    }
    sys.path.insert(0, str(REPO))
    import platform_compat as pc  # the same helper module app.py imports

    # app.py's own imports, replayed: the lifted rules reach for psutil,
    # urllib, datetime… exactly as the file wrote them.
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                if name in ns:
                    continue
                try:
                    import importlib

                    importlib.import_module(alias.name)
                except ImportError:
                    continue
                # `import urllib.request` binds `urllib`, not the submodule.
                ns[name] = sys.modules[alias.name.split(".")[0]]
        elif isinstance(node, ast.ImportFrom) and node.module:
            try:
                mod = __import__(node.module, fromlist=["*"])
            except ImportError:
                continue
            for alias in node.names:
                # A name this test deliberately replaces (jsonify -> identity,
                # so the payload can be compared with Flask's own bytes) stays.
                if (alias.asname or alias.name) in ns:
                    continue
                ns[alias.asname or alias.name] = getattr(mod, alias.name, None)

    ns["pc"] = pc
    ns.update(extra)
    ns.update(inject)
    body = [node for _, node in sorted(chosen.values())]
    exec(
        compile(
            ast.fix_missing_locations(ast.Module(body=body, type_ignores=[])),
            "<%s lift>" % pathlib.Path(path).name,
            "exec",
        ),
        ns,
    )
    return ns


def _installer_seam():
    """installer.py's port gate, lifted (app.py delegates `_port_listening`).

    Importing installer for real would run its CLI plumbing; the functions app.py
    calls are all this oracle needs, and they come from the file.
    """
    ns = _lift_from(
        pathlib.Path(REPO, "installer.py"),
        ["_port_listening", "_port_connect", "_listening_ports"],
        inject={},
        extra={"_PORT_CACHE": {},
               "_LISTENER_SNAPSHOT": {"ports": None, "ts": 0.0}},
    )
    seam = type("installer_seam", (), {})()
    for key, value in ns.items():
        if key.startswith("_"):
            setattr(seam, key, value)
    return seam


def services_py(cards: dict) -> dict:
    ns = _lift_from(
        pathlib.Path(REPO, "app.py"),
        ["get_services"],
        inject={"SERVICES": cards, "SETTINGS": {}, "installer": _installer_seam()},
        extra={},
    )
    try:
        return ns["get_services"]()
    except NameError as exc:
        # The oracle must stay the file, not a copy of it: when app.py's
        # service read reaches for something the lift does not carry, say so.
        pytest.fail(
            f"app.py's service read now needs {getattr(exc, 'name', exc)!r}, which "
            "the lift neither finds in app.py nor injects — update this seam"
        )


@pytest.fixture(scope="module")
def fixture_tree(tmp_path_factory):
    cfg = tmp_path_factory.mktemp("services-cfg")
    log = cfg / "strata.log"
    log.write_text("Downloading the model files: 12.5 of 84.5 GB\n", encoding="utf-8")
    engine = HTTPServer(("127.0.0.1", 0), EngineHandler)
    threading.Thread(target=engine.serve_forever, daemon=True).start()
    dead = free_port()
    cards = cards_fixture(engine.server_address[1], dead, str(log))
    (cfg / "services.json").write_text(json.dumps(cards), encoding="utf-8")
    # A live process whose argv[0] is the pattern — the same shape a real
    # service card has: a named process whose port answers.
    proc = subprocess.Popen(["bash", "-c", f"exec -a {PNAME} sleep 120"])
    time.sleep(0.5)
    try:
        yield {"cfg": cfg, "cards": cards, "engine": engine, "dead": dead}
    finally:
        proc.terminate()
        engine.shutdown()
        engine.server_close()


# ----------------------------------------------------------------- tests ----

def test_service_cards_match_app_py_byte_for_byte(fixture_tree):
    with Shell(f"http://127.0.0.1:{fixture_tree['dead']}", str(fixture_tree["cfg"])) as sh:
        r = requests.get(f"{sh.base}/api/services", timeout=25)
        assert r.status_code == 200, r.text[:400]
        raw = r.content
        shell = json.loads(raw)
    oracle = services_py(fixture_tree["cards"])

    assert set(shell) == set(oracle), (sorted(shell), sorted(oracle))
    for key in oracle:
        assert set(shell[key]) == set(oracle[key]), (
            key,
            sorted(set(shell[key]) ^ set(oracle[key])),
        )

    # What the Python says about each fixture shape is the claim under test...
    assert oracle["fake"]["status"] == "running", oracle["fake"]
    assert oracle["fake"]["chat_harness"] == "hermes"
    # app.py:12440 — the shim defaults on for lmstudio/ollama only.
    assert oracle["fake"]["metrics_shim"] is False, oracle["fake"]
    assert oracle["shim"]["metrics_shim"] is False
    assert shell["shim"]["metrics_shim"] is False
    assert oracle["fake"]["loader"] is None
    assert oracle["fake"]["full_name"] == "M-7B"
    assert oracle["fake"]["models_served"] in (0, 1), oracle["fake"]
    # The probe answers with the engine's own window when /props or /v1/models
    # carries one; with neither, it reports nothing (not the launch default).
    assert oracle["fake"]["context"] in (8192, 4096, None), oracle["fake"]["context"]
    assert oracle["gone"]["status"] == "stopped", oracle["gone"]
    # A stopped card does not report the field at all (the status dict merges
    # what it measured; nothing measured, nothing merged).
    assert "models_served" not in oracle["gone"], oracle["gone"]
    assert "models_served" not in shell["gone"], shell["gone"]
    assert oracle["gone"]["port"] == fixture_tree["dead"]
    assert oracle["dock"]["status"] == "stopped", oracle["dock"]
    assert oracle["bad"]["status"] == "error", oracle["bad"]
    assert oracle["bad"]["message"] == "'process_pattern'", oracle["bad"]
    assert oracle["strat"]["status"] == "running", oracle["strat"]
    assert oracle["strat"]["loader"] == "strata"
    assert oracle["strat"]["phase"] == {
        "kind": "files",
        "have_gb": 12.5,
        "total_gb": 84.5,
    }, oracle["strat"]["phase"]

    # ...and the shell has to make the same claim about the same machine.
    for key in oracle:
        assert shell[key].get("status") == oracle[key]["status"], (key, shell[key])
    assert shell["strat"]["phase"] == oracle["strat"]["phase"]
    assert shell["fake"]["models_served"] == oracle["fake"]["models_served"]
    assert shell["fake"]["context"] == oracle["fake"]["context"]
    assert shell["bad"].get("message") == oracle["bad"]["message"]
    assert shell["fake"]["pid"], "the process-pattern card must find the live pid"

    # Bytes: Flask's serialization of the oracle, with this moment's
    # measurements taken from the shell, equals the shell's bytes.
    merged = {}
    for key, card in oracle.items():
        copy = dict(card)
        for field in DRIFT_KEYS:
            if field in copy:
                assert field in shell[key], f"{key} lost {field}"
                copy[field] = shell[key][field]
        merged[key] = copy
    assert envelope(merged) == raw, (
        f"oracle={envelope(merged)[:500]!r}\nshell ={raw[:500]!r}"
    )


def test_stopped_cards_report_the_same_nothing(fixture_tree):
    """A card with no process and no container reports identical absence."""
    with Shell(f"http://127.0.0.1:{fixture_tree['dead']}", str(fixture_tree["cfg"])) as sh:
        shell = requests.get(f"{sh.base}/api/services", timeout=25).json()
    oracle = services_py(fixture_tree["cards"])
    for key in ("gone", "dock"):
        for field in (
            "pid",
            "uptime",
            "uptime_seconds",
            "cpu_percent",
            "memory_mb",
            "gpu_memory_mb",
            "models_served",
        ):
            assert shell[key].get(field) == oracle[key].get(field), (
                key,
                field,
                shell[key].get(field),
                oracle[key].get(field),
            )
    assert "watchdog" in oracle["fake"], "a process-pattern card carries its watchdog"
    assert shell["fake"]["watchdog"] == oracle["fake"]["watchdog"]


# ------------------------------------------------------------ live machine --

def live_backend_available() -> bool:
    try:
        return requests.get(f"{BACKEND}/api/health", timeout=3).status_code < 500
    except requests.RequestException:
        return False


@pytest.mark.skipif(
    not (
        pathlib.Path(REAL_CONFIG_DIR, "services.json").exists()
        and live_backend_available()
    ),
    reason="no live backend/config dir on this machine",
)
def test_real_machine_cards_match_the_live_backend():
    """Same machine, same config dir: the shell's claims about reality agree
    with the Flask backend's, except for the fields that measure a moment.
    """
    dead = free_port()
    with Shell(f"http://127.0.0.1:{dead}", REAL_CONFIG_DIR) as sh:
        mine = requests.get(f"{sh.base}/api/services", timeout=40).json()
    theirs = requests.get(f"{BACKEND}/api/services", timeout=40).json()

    assert set(mine) == set(theirs), (sorted(set(mine) ^ set(theirs)))
    for key in theirs:
        a, b = mine[key], theirs[key]
        assert set(a) == set(b), (key, sorted(set(a) ^ set(b)))
        for field in (
            "name",
            "port",
            "status",
            "loader",
            "metrics_shim",
            "chat_harness",
            "model",
            "full_name",
            "message",
        ):
            assert a.get(field) == b.get(field), (key, field, a.get(field), b.get(field))
        if b.get("pid"):
            assert a["pid"] == b["pid"], (key, a["pid"], b["pid"])
        for field in ("gpus", "default_params"):
            assert a.get(field) == b.get(field), (key, field)
        # The one field this phase leaves to the supervisor on purpose: the
        # restart table is the backend process's memory (services.rs documents
        # the gap). The shell answers null — "no supervisor has ticked here" —
        # and when it owns the supervisor it answers for real.
