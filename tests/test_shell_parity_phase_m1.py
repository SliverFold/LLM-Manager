"""M.1 parity: the Docker media engines answered by the Rust shell.

Flag OFF  -> POST /api/media/radiance/start, /api/media/paiton/start and
             /api/media/stop relay the fake backend's bytes untouched
             (byte-compared).
Flag ON   -> the shell answers locally; the oracle is the REAL app.py
             radiance_media_start / paiton_media_start / media_stop through
             app.test_client(). Compared per call: HTTP status, the raw JSON
             body, AND the argv the route handed to docker (a PATH shim logs
             every call), plus the generated radiance_media.yaml bytes.

Nothing real is ever started: the `docker` on PATH is a shim, so no image is
pulled and no container is created. `stat -c %g /dev/kfd` stays real (both
engines run on this host, so uid/gid and the kfd group match by construction).

Ordering this file pins (deliberate python quirks, not bugs to fix here):
  * the start routes answer the docker guard BEFORE body validation, while
    media_stop resolves the container name (400) BEFORE the guard;
  * `int(body.get('port') or default)` treats 0/""/false/[] as "not given",
    while `gpu` has no such fallback, so gpu="" raises ValueError;
  * a bad coercion becomes the GLOBAL handler's 500 envelope, with
    ValueError for strings and TypeError for containers.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_m1.py
"""
import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest

requests = pytest.importorskip("requests")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

import app as appmod  # noqa: E402
from installer import RADIANCE_MODELS as RADIANCE  # noqa: E402
from test_shell_parity_phase_g6 import FakeBackend, Shell  # noqa: E402

REAL_HOME = str(Path.home())  # what app.py's import-time Path.home() saw
MEDIA_NAME = next(n for n, c in RADIANCE.items() if c.get("kind") != "llm")
MEDIA_FILE = RADIANCE[MEDIA_NAME]["file"]
LLM_NAME = next(n for n, c in RADIANCE.items() if c.get("kind") == "llm")

# The docker shim: logs argv, then behaves per DOCKER_STUB_MODE.
#   empty    - no containers anywhere, run/stop succeed
#   running  - the container named in DOCKER_STUB_RUNNING is "running"
#   runfail  - docker run exits 125 with text on stderr
#   stopfail - docker stop exits 1 with text on stderr
DOCKER_SHIM = r"""#!/usr/bin/env python3
import json, os, sys
log = os.environ["DOCKER_STUB_LOG"]
with open(log, "a") as f:
    f.write(json.dumps(sys.argv) + "\n")
mode = os.environ.get("DOCKER_STUB_MODE", "empty")
a = sys.argv[1:]
if a and a[0] == "ps":
    filt = a[-1] if a and a[-2] == "--filter" else ""
    if mode == "running" and filt.strip() == "name=^%s$" % os.environ.get("DOCKER_STUB_RUNNING", ""):
        print("abc123def456")
    sys.exit(0)
if a and a[0] == "rm":
    sys.exit(0)
if a and a[0] == "run":
    if mode == "runfail":
        sys.stderr.write("docker: Error response from daemon: pull access denied\n")
        sys.exit(125)
    print("c0ffee1234")
    sys.exit(0)
if a and a[0] == "stop":
    if mode == "stopfail":
        sys.stderr.write("Error response from daemon: No such container: " + a[-1] + "\n")
        sys.exit(1)
    print(a[-1])
    sys.exit(0)
sys.exit(0)
"""


def make_docker_stub(tmp_path, name, with_docker=True):
    d = tmp_path / name
    d.mkdir(exist_ok=True)
    if with_docker:
        s = d / "docker"
        s.write_text(DOCKER_SHIM)
        s.chmod(s.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return d


def argv_of(log_path):
    if not os.path.exists(log_path):
        return []
    return [json.loads(l) for l in open(log_path).read().splitlines() if l]


def clear(log_path):
    open(log_path, "w").close()


class Engines:
    """One case: the same fixture home, one in-process oracle, one shell."""

    def __init__(self, request, tmp_path, media_owner=True, with_docker=True,
                 mode="empty", running="", hf_token=None, bare_path=False):
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.scripts = tmp_path / "scripts"
        (self.home / "radiance" / "models").mkdir(parents=True, exist_ok=True)
        self.yaml_path = self.scripts / "media" / "radiance_media.yaml"

        # Oracle: PATH shim + a home that holds (or does not hold) weights.
        # bare_path drops the real PATH entirely, which is how 'no docker
        # installed' gets tested without breaking anything else in reach.
        od = make_docker_stub(tmp_path, "oracle-bin", with_docker)
        self.oracle_log = str(tmp_path / "oracle.argv")
        oracle_path = str(od) if bare_path else f"{od}{os.pathsep}{os.environ['PATH']}"
        self._mp_o = []
        for k, v in (("PATH", oracle_path),
                     ("HOME", str(self.home)),
                     ("DOCKER_STUB_LOG", self.oracle_log),
                     ("DOCKER_STUB_MODE", mode),
                     ("DOCKER_STUB_RUNNING", running)):
            self._mp_o.append((k, os.environ.get(k)))
            os.environ[k] = v
        self._scripts_real = appmod._scripts_dir
        appmod._scripts_dir = lambda cfg=None: str(self.scripts / "generated")
        # PAITON_MEDIA's 'cache' entries are str(Path.home()/...) evaluated at
        # IMPORT time (app.py:16894), so an after-the-fact HOME pin leaves the
        # oracle pointing at the real desktop while the shell resolves HOME per
        # request. Move those entries into the fixture home; on the live box
        # both processes share one HOME, so this is harness bias, not a port gap.
        self._pm_patched = []
        for spec in appmod.PAITON_MEDIA.values():
            c = spec.get("cache")
            if isinstance(c, str) and c.startswith(REAL_HOME + os.sep):
                self._pm_patched.append((spec, c))
                spec["cache"] = str(self.home) + c[len(REAL_HOME):]

        # Shell: same shim shape, its own log, its own repo dir for scripts.
        sd = make_docker_stub(tmp_path, "shell-bin", with_docker)
        self.shell_log = str(tmp_path / "shell.argv")
        env = {"PATH": str(sd) if bare_path else f"{sd}{os.pathsep}{os.environ['PATH']}",
               "DOCKER_STUB_LOG": self.shell_log,
               "DOCKER_STUB_MODE": mode,
               "DOCKER_STUB_RUNNING": running,
               "MANAGER_REPO_DIR": str(tmp_path / "repo")}
        # The shell resolves <repo>/scripts/generated the same way python does
        # a relative generated_scripts_dir, so point MANAGER_REPO_DIR at the
        # fixture and symlink 'scripts' inside it. That keeps both engines'
        # yaml paths byte-identical only if the repo dir matches; instead pin
        # the absolute path in both engines' platform config is overkill here:
        # compare the argv with the two repo roots normalized.
        if media_owner:
            env["MANAGER_MEDIA_OWNER"] = "shell"
        if hf_token:
            (self.home / ".cache" / "huggingface").mkdir(parents=True, exist_ok=True)
            (self.home / ".cache" / "huggingface" / "token").write_text(hf_token + "\n")
        self.be = FakeBackend()
        self.shell = Shell(self.be.origin, str(self.home), False,
                           str(tmp_path / "cfg"), watchdog_owner=False,
                           extra_env=env)
        request.addfinalizer(self.close)

    def close(self):
        self.shell.proc.terminate()
        appmod._scripts_dir = self._scripts_real
        for spec, c in self._pm_patched:
            spec["cache"] = c
        for k, v in self._mp_o:
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # ---- calls -----------------------------------------------------------
    def both(self, route, payload, raw=None):
        """Call each engine separately (each gets a clean argv log) and
        compare status + body + the docker argv it asked for."""
        o_resp = appmod.app.test_client().post(
            route, data=json.dumps(payload), content_type="application/json")
        o_argv = argv_of(self.oracle_log)
        clear(self.oracle_log)
        s_resp = requests.post(self.shell.origin + route, json=payload, timeout=10)
        s_argv = argv_of(self.shell_log)
        clear(self.shell_log)
        assert s_resp.status_code == o_resp.status_code, (
            route, payload, o_resp.status_code, s_resp.status_code,
            o_resp.get_data(), s_resp.text)
        assert s_resp.content == o_resp.get_data(), (
            route, payload, o_resp.get_data(), s_resp.text)
        return o_resp.get_json(), self.norm(o_argv), self.norm(s_argv)

    def norm(self, argv_list):
        """Two harness-side differences are not port differences: argv[0] is
        each engine's own absolute stub path, and the generated yaml resolves
        under different repo roots (python: the real repo; shell:
        MANAGER_REPO_DIR). Fold both to one token; everything else is exact."""
        out = []
        for argv in argv_list:
            out.append([("docker" if i == 0 else
                         re.sub(r"^.*?/?scripts/generated/", "SG/", a))
                        for i, a in enumerate(argv)])
        return out

    @staticmethod
    def run_of(argv_list):
        """The `docker run` line, whichever pre-checks came before it."""
        runs = [a for a in argv_list if a[1:2] == ["run"]]
        assert len(runs) == 1, argv_list
        return runs[0]


@pytest.fixture()
def eng(request, tmp_path):
    return Engines(request, tmp_path)


# ---------------------------------------------------------------- flag off

def test_flag_off_relays_bytes_untouched(request, tmp_path):
    e = Engines(request, tmp_path, media_owner=False)
    for route, payload in (("/api/media/radiance/start", {"model": MEDIA_NAME}),
                           ("/api/media/paiton/start", {"slug": "qwen-image-21"}),
                           ("/api/media/stop", {"engine": "radiance"})):
        hits_before = len(e.be.hits)
        r = requests.post(e.shell.origin + route, json=payload, timeout=10)
        assert r.content == b'{"success": true}\n', (route, r.content)
        assert len(e.be.hits) == hits_before + 1, f"{route} never reached the backend"
        assert argv_of(e.shell_log) == [], "flag-off must not touch docker locally"


# ---------------------------------------------------------------- the guard

def test_guard_answers_before_validation_on_start_routes(request, tmp_path):
    """No docker CLI: both engines say the same words, and they say them even
    when the body is also invalid (start routes check the guard first)."""
    e = Engines(request, tmp_path, with_docker=False, bare_path=True)
    body, o_argv, s_argv = e.both("/api/media/paiton/start", {"slug": "not-a-slug"})
    assert body["success"] is False
    assert body["message"].startswith("Docker is not installed")
    assert s_argv == []
    body, _, _ = e.both("/api/media/radiance/start", {"model": "anything"})
    assert body["message"].startswith("Docker is not installed")


def test_media_stop_validates_before_the_guard(request, tmp_path):
    """media_stop is the opposite order: a bad engine name is a 400 about the
    engine even with no docker installed."""
    e = Engines(request, tmp_path, with_docker=False, bare_path=True)
    body, o_argv, s_argv = e.both("/api/media/stop", {"engine": "comfyui"})
    assert body["message"] == "engine=radiance or paiton+slug required"
    body, _, _ = e.both("/api/media/stop", {"engine": "paiton", "slug": "nope"})
    assert body["message"] == "engine=radiance or paiton+slug required"
    assert s_argv == []


# ---------------------------------------------------------------- radiance

def test_radiance_start_writes_the_same_yaml_and_argv(request, tmp_path):
    e = Engines(request, tmp_path)
    (e.home / "radiance" / "models" / MEDIA_FILE).write_text("weights")
    body, o_argv, s_argv = e.both("/api/media/radiance/start",
                                  {"model": MEDIA_NAME, "gpus": [0, 1, 2]})
    assert body == {"success": True, "model": MEDIA_NAME, "port": 8004,
                    "url": "http://127.0.0.1:8004/"}
    assert o_argv == s_argv, (o_argv, s_argv)
    # rm -f first, then run; three gpus truncate to two.
    assert o_argv[0][:4] == ["docker", "rm", "-f", "manager-media-radiance"]
    run = e.run_of(o_argv)
    assert run[:6] == ["docker", "run", "-d", "--rm", "--name", "manager-media-radiance"]
    assert "--network" in run and run[run.index("--network") + 1] == "host"
    assert run[-3:] == ["ghcr.io/stilldeadcode/radiance:latest", "--config",
                        "/etc/radiance/radiance.yaml"]
    assert "cards" not in " ".join(run), "gpu cards live in the yaml, not argv"
    assert not any(MEDIA_NAME in a for a in run), "model name must not reach argv"


def test_radiance_yaml_bytes_match_between_engines(request, tmp_path):
    e = Engines(request, tmp_path)
    (e.home / "radiance" / "models" / MEDIA_FILE).write_text("weights")
    appmod.app.test_client().post("/api/media/radiance/start",
                                  json={"model": MEDIA_NAME, "gpus": ["1"]})
    o_yaml = (e.scripts / "generated" / "media" / "radiance_media.yaml").read_bytes()
    requests.post(e.shell.origin + "/api/media/radiance/start",
                  json={"model": MEDIA_NAME, "gpus": ["1"]}, timeout=10)
    s_yaml = (e.tmp / "repo" / "scripts" / "generated" / "media" / "radiance_media.yaml").read_bytes()
    assert o_yaml == s_yaml, (o_yaml, s_yaml)
    assert b"cards: [1]" in o_yaml and b"tp: 1" in o_yaml


def test_radiance_port_zero_is_not_a_port(request, tmp_path):
    e = Engines(request, tmp_path)
    (e.home / "radiance" / "models" / MEDIA_FILE).write_text("weights")
    body, o_argv, s_argv = e.both("/api/media/radiance/start",
                                  {"model": MEDIA_NAME, "port": 0})
    assert body["port"] == 8004, "int(port or default): 0 means not given"
    body, _, _ = e.both("/api/media/radiance/start",
                        {"model": MEDIA_NAME, "port": "8123"})
    assert body["port"] == 8123


def test_radiance_bad_coercions_share_the_500_envelope(request, tmp_path):
    e = Engines(request, tmp_path)
    (e.home / "radiance" / "models" / MEDIA_FILE).write_text("weights")
    for payload, kind in (({"model": MEDIA_NAME, "gpus": ["abc"]}, "ValueError"),
                          ({"model": MEDIA_NAME, "gpus": [[]]}, "TypeError"),
                          ({"model": MEDIA_NAME, "port": "nope"}, "ValueError")):
        body, _, _ = e.both("/api/media/radiance/start", payload)
        assert body["message"] == (
            f"Internal error ({kind}) — details in the manager log and alerts")


def test_radiance_rejects_llm_models_and_missing_weights(request, tmp_path):
    e = Engines(request, tmp_path)
    body, _, _ = e.both("/api/media/radiance/start", {"model": LLM_NAME})
    assert body["message"] == f"{LLM_NAME} is not a media model in the Radiance catalog"
    body, _, _ = e.both("/api/media/radiance/start", {"model": 5})
    assert body["message"] == "5 is not a media model in the Radiance catalog"
    (e.home / "radiance" / "models" / MEDIA_FILE).write_text("weights")
    (e.home / "radiance" / "models" / MEDIA_FILE).unlink()
    body, _, _ = e.both("/api/media/radiance/start", {"model": MEDIA_NAME})
    assert body["message"] == (f"{MEDIA_FILE} not downloaded yet — use the Radiance card first")


def test_radiance_run_failure_reports_the_tail(request, tmp_path):
    e = Engines(request, tmp_path, mode="runfail")
    (e.home / "radiance" / "models" / MEDIA_FILE).write_text("weights")
    body, o_argv, s_argv = e.both("/api/media/radiance/start", {"model": MEDIA_NAME})
    assert body["success"] is False
    assert body["message"].startswith("docker: Error response from daemon")
    assert o_argv == s_argv


# ---------------------------------------------------------------- paiton

def test_paiton_unknown_slug(request, tmp_path):
    e = Engines(request, tmp_path)
    body, _, _ = e.both("/api/media/paiton/start", {"slug": "nope"})
    assert body["message"] == "Unknown Paiton media model: nope"
    body, _, _ = e.both("/api/media/paiton/start", {"slug": 5})
    assert body["message"] == "Unknown Paiton media model: 5"


def test_paiton_qwen_start_argv_matches_with_hf_token(request, tmp_path):
    e = Engines(request, tmp_path, hf_token="hf_faketoken123")
    body, o_argv, s_argv = e.both("/api/media/paiton/start",
                                  {"slug": "qwen-image-21", "gpu": 1})
    assert body == {"success": True, "slug": "qwen-image-21", "port": 8191,
                    "url": "http://127.0.0.1:8191/"}
    assert o_argv == s_argv, (o_argv, s_argv)
    run = e.run_of(o_argv)
    assert run[:6] == ["docker", "run", "-d", "--rm", "--name", "paiton-qwen-image21"]
    assert run[run.index("-e") + 1] == "HIP_VISIBLE_DEVICES=1"
    assert "HF_TOKEN=hf_faketoken123" in run
    assert run[run.index("-p") + 1] == "127.0.0.1:8191:8191"
    assert "--user" not in run, "qwen has user=False"


def test_paiton_minimax_user_arm_and_shared_port_conflict(request, tmp_path):
    e = Engines(request, tmp_path)
    body, o_argv, s_argv = e.both("/api/media/paiton/start", {"slug": "minimax-h3"})
    assert body["success"] is True and body["port"] == 30000
    assert o_argv == s_argv, (o_argv, s_argv)
    run = e.run_of(o_argv)
    ga = [run[i + 1] for i, a in enumerate(run) if a == "--group-add"]
    assert len(ga) == 2 and ga[0].strip().isdigit() and ga[1] == "video"
    assert run[run.index("--user") + 1].count(":") == 1
    assert "HOME=/tmp" in run
    assert run[run.index("-p") + 1] == "127.0.0.1:30000:30000"
    assert run[-1] == "http"

    # Now claim :30000 with LTX running in the shim's view.
    e2 = Engines(request, e.tmp / "conflict", running="paiton-ltx-2.5",
                 mode="running")
    body, _, s_argv = e2.both("/api/media/paiton/start", {"slug": "minimax-h3"})
    assert body["success"] is False
    assert body["message"] == ("Port 30000 is held by LTX-2.5 (video+audio) — "
                              "stop it first or pick another port")
    assert s_argv and all(a[1] == "ps" for a in s_argv), s_argv
    assert not any(a[1] in ("rm", "run") for a in s_argv), \
        "the conflict must be detected before any docker rm"


def test_paiton_gpu_field_has_no_or_fallback(request, tmp_path):
    e = Engines(request, tmp_path)
    # gpu="" and gpu=[] raise; gpu=0 stays 0 (both visible in the argv).
    for payload, kind in (({"slug": "qwen-image-21", "gpu": ""}, "ValueError"),
                          ({"slug": "qwen-image-21", "gpu": []}, "TypeError")):
        body, _, _ = e.both("/api/media/paiton/start", payload)
        assert body["message"].startswith(f"Internal error ({kind})")
    _, o_argv, s_argv = e.both("/api/media/paiton/start", {"slug": "qwen-image-21", "gpu": 0})
    assert any(a == "HIP_VISIBLE_DEVICES=0" for a in o_argv[1])
    assert o_argv == s_argv


# ---------------------------------------------------------------- stop

def test_media_stop_success_and_failure(request, tmp_path):
    e = Engines(request, tmp_path)
    body, o_argv, s_argv = e.both("/api/media/stop", {"engine": "radiance"})
    assert body == {"success": True, "message": None}
    assert o_argv == [["docker", "stop", "--time", "30", "manager-media-radiance"]]
    assert s_argv == o_argv

    e2 = Engines(request, e.tmp / "stopfail", mode="stopfail")
    body, o_argv, s_argv = e2.both("/api/media/stop",
                                   {"engine": "paiton", "slug": "ltx-2-5"})
    assert body["success"] is False
    assert body["message"].startswith("Error response from daemon: No such container")
    assert s_argv == o_argv == [["docker", "stop", "--time", "30", "paiton-ltx-2.5"]]
