"""G7 (launcher stop, docker + empty-pattern branches).

The live strata card is a CONTAINER card: stop goes down the docker
wait-for-gone branch, not the pattern-kill loop. The real docker daemon
is never called here — a stub on PATH answers ps/inspect/kill from state
files, byte-faithful to app.py's exact commands ({{.State}} for
_docker_state, {{.Names}} for the wait loop, inspect {{.State.Pid}).

Branch 2 (bug-hunt found): process_pattern "" — Python's `if pattern:`
is falsy and skips the kill loop entirely. An unguarded Some("") in the
port built regex '' -> pkill -9 -f '' against EVERYTHING. The g7empty
card proves the skip: the stub survives the stop in both engines.

The 120 s graceful->docker kill escalation is deadline math reviewed
against app.py (120/30/15/2/1 all match) — not wall-clock tested.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_g7.py
"""
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_shell_parity_phase_g6 import (  # noqa: E402
    FakeBackend, Shell, build_config, norm, spawn_stub, wait_dead)

DOCKER_STUB = r"""#!/bin/bash
fmt=""
prev=""
for a in "$@"; do
  case "$prev" in --format) fmt="$a";; esac
  prev="$a"
done
case "$1" in
  ps)
    if [ -f "$G7_DOCKER_UP" ]; then
      case "$fmt" in *State*) echo running;; *) echo g7ctr;; esac
    fi
    exit 0;;
  inspect)
    if [ -f "$G7_DOCKER_UP" ]; then cat "$G7_DOCKER_PID"
    else echo "Error: No such object: g7ctr" >&2; exit 1; fi;;
  kill)
    rm -f "$G7_DOCKER_UP"; echo g7ctr;;
  *) exit 0;;
esac
"""

STOP_CTR = '#!/bin/bash\necho g7-ctr-stop\nrm -f "$G7_DOCKER_UP"\n'
STOP_OK = "#!/bin/bash\necho stopping\n"


class Health404(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


def test_docker_and_empty_pattern_stop_parity(tmp_path):
    import app as appmod
    from _pytest.monkeypatch import MonkeyPatch

    # fake docker on PATH for BOTH engines (shell subprocess inherits env)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(DOCKER_STUB)
    stub.chmod(0o755)
    up = tmp_path / "ctr.up"
    pidfile = tmp_path / "ctr.pid"

    old_path, old_up, old_pid = (os.environ.get("PATH"),
                                 os.environ.get("G7_DOCKER_UP"),
                                 os.environ.get("G7_DOCKER_PID"))
    os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
    os.environ["G7_DOCKER_UP"] = str(up)
    os.environ["G7_DOCKER_PID"] = str(pidfile)

    # mini :PORT/health responder for the empty-pattern card (any HTTP
    # response, even 404, = port alive in both engines)
    mini = ThreadingHTTPServer(("127.0.0.1", 0), Health404)
    threading.Thread(target=mini.serve_forever,
                     kwargs={"poll_interval": 0.05}, daemon=True).start()

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    ok = scripts / "stop_ok.sh"
    ok.write_text(STOP_OK)
    ok.chmod(0o755)
    ctr = scripts / "stop_ctr.sh"
    ctr.write_text(STOP_CTR)
    ctr.chmod(0o755)

    cards = {
        "g7ctr": {
            "name": "G7 Ctr", "kind": "vllm",
            "container_name": "g7ctr", "port": 8931,
            "stop_script": str(ctr), "start_script": str(ok),
            "enabled": True,
        },
        "g7empty": {
            "name": "G7 Empty", "kind": "llama_cpp",
            "process_pattern": "", "port": mini.server_address[1],
            "stop_script": str(ok), "start_script": str(ok),
            "enabled": True,
        },
    }
    cfg = build_config(tmp_path, cards)
    home = tmp_path / "home"
    home.mkdir()
    be = FakeBackend()
    sh = Shell(be.origin, str(home), launcher_owner=True, config_dir=cfg)

    ctr_proc = None
    mp = MonkeyPatch()
    try:
        bells = []
        mp.setattr(appmod, "SERVICES", cards)
        mp.setattr(appmod, "_stop_harness", lambda k: None)
        mp.setattr(appmod, "_totals_flush_now", lambda r: None)
        mp.setattr(appmod, "_wd_stop_ts_persist", lambda k, ts: None)
        mp.setattr(appmod, "_litellm_routes_may_have_changed",
                   lambda reason="": bells.append(reason))

        def ctr_up():
            nonlocal ctr_proc
            if ctr_proc is None or ctr_proc.poll() is not None:
                ctr_proc = subprocess.Popen(["bash", "-c",
                                             "exec -a g7ctr-proc sleep 3600"])
            up.touch()
            pidfile.write_text(str(ctr_proc.pid))

        # --- oracle: container card stops through the docker branch ---
        ctr_up()
        import time
        time.sleep(0.3)  # port-listener table + probe settle
        o1 = appmod.app.test_client().post("/api/service/g7ctr/stop")
        assert o1.status_code == 200, o1.get_data()
        j1 = o1.get_json()
        assert j1["message"] == "Service stopped" and not up.exists()

        # --- oracle: empty-pattern card -> kill loop skipped entirely ---
        stub_proc = spawn_stub("g7everything-proc")
        try:
            o2 = appmod.app.test_client().post("/api/service/g7empty/stop")
            assert o2.status_code == 200, o2.get_data()
            assert stub_proc.poll() is None, "oracle killed on empty pattern"
            j2 = o2.get_json()
            assert j2["message"] == "Service stopped"

            # --- shell: same two branches, fresh state each time ---
            ctr_up()
            s1 = requests.post(sh.origin + "/api/service/g7ctr/stop",
                               timeout=30)
            assert s1.status_code == 200, s1.content
            n1 = norm(j1) == norm(s1.json())
            assert n1, (j1, s1.json())

            s2 = requests.post(sh.origin + "/api/service/g7empty/stop",
                               timeout=30)
            assert s2.status_code == 200, s2.content
            assert norm(j2) == norm(s2.json()), (j2, s2.json())
            # the guard: nothing was pkill -f ''-ed; the stub is alive
            import time as _t
            _t.sleep(2.0)
            assert stub_proc.poll() is None, "shell killed on empty pattern"
            assert pc_pids("g7everything-proc")

            # stop-intent file written by the shell's stops
            ts = json.loads((cfg / "watchdog_stop_ts.json").read_text())
            assert "g7ctr" in ts and "g7empty" in ts

            # both stops rang the routes bell exactly once each
            assert sorted(bells) == ["service stop: g7ctr",
                                     "service stop: g7empty"], bells
        finally:
            stub_proc.kill()
            wait_dead("g7everything-proc")
    finally:
        # g6 calls mp.undo() in its cleanups; this manual MonkeyPatch (not
        # the auto-undoing fixture) must be undone HERE or its no-op stubs —
        # _wd_stop_ts_persist above all — leak into every later test that
        # imports app (test_watchdog_owner_flag lost a real file-write to
        # exactly this).
        mp.undo()
        sh.stop()
        be.httpd.shutdown()
        mini.shutdown()
        if ctr_proc is not None:
            ctr_proc.kill()
        if old_path is not None:
            os.environ["PATH"] = old_path
        for k, v in (("G7_DOCKER_UP", old_up), ("G7_DOCKER_PID", old_pid)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def pc_pids(pattern):
    import platform_compat as pc
    return pc.pids_matching(pattern)
