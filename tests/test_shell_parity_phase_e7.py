"""Phase E.7: the compaction card's two writers, answered by the shell.

  POST /api/frontends/compaction   app.py `set_frontends_compaction`
  POST /api/hermes/profiles/vcc    app.py `hermes_profiles_vcc`

Both drive the `hermes` CLI as a subprocess, so the thing under test here is
the ORCHESTRATION: which CLI calls run, in which order, with which env. The
fixture replaces the CLI with a bash stub that logs every call (argv plus
whether HERMES_HOME was pinned, popped, or set) — the expected log lines are
transcribed from frontends.py / installer.py, including the two different
env families (frontends pops HERMES_HOME for 'default'; installer pins the
profile home) and the unset-after-set ordering of null_token_counters.

Also pinned: the mixed-targets relay (a `targets` entry beyond hermes/vcc
relays the WHOLE request — with the dead backend fixture that means a 5xx
and an empty CLI log) and the platform.json vcc_auto_engine write (json.dump
indent=4, NO trailing newline, key appended after existing ones).

Like E.6, the shell runs against a temp config tree and a port nothing
listens on, and HOME points at a temp Hermes tree, so nothing touches the
live config/ or the live :3000.
"""

import json
import os
import socket
import subprocess
import time

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

FAKE_CLI = """#!/usr/bin/env bash
{ printf 'HOME=%s' "${HERMES_HOME-<<UNSET>>}"
  for a in "$@"; do printf ' | %s' "$a"; done
  printf '\\n'; } >> "$FAKE_HERMES_LOG"
exit 0
"""


def flask_body(payload) -> str:
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    )


class Shell:
    def __init__(self, config_dir, hermes_root, log_path):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_DRM_DIR", "HERMES_HOME", "HERMES_BIN"):
            env.pop(k, None)
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        self.backend_port = dead.getsockname()[1]
        dead.close()
        env["BACKEND_ORIGIN"] = f"http://127.0.0.1:{self.backend_port}"
        env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        env["MANAGER_REPO_DIR"] = REPO
        # the whole point of the fixture: a temp ~/.hermes and a stub CLI
        env["HOME"] = str(hermes_root)
        env["FAKE_HERMES_LOG"] = str(log_path)
        stub = hermes_root / "fake-hermes"
        stub.write_text(FAKE_CLI)
        stub.chmod(0o755)
        env["HERMES_BIN"] = str(stub)  # frontends.py honours $HERMES_BIN
        # installer._hermes_bin ignores HERMES_BIN and does `which hermes`,
        # so the stub must be first on PATH or the REAL CLI would run.
        binp = hermes_root / "bin"
        binp.mkdir(exist_ok=True)
        (binp / "hermes").write_text(FAKE_CLI)
        (binp / "hermes").chmod(0o755)
        env["PATH"] = f"{binp}{os.pathsep}{env.get('PATH', '')}"
        log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=log, stderr=log)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                requests.get(f"http://127.0.0.1:{self.port}/.shell/info", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        self.proc.kill()
        raise RuntimeError("shell fixture did not come up")

    def post(self, path, payload):
        return requests.post(
            f"http://127.0.0.1:{self.port}{path}", json=payload, timeout=5
        )

    def kill(self):
        self.proc.kill()
        self.proc.wait(timeout=5)


@pytest.fixture()
def env(tmp_path):
    cfg = tmp_path / "config"
    cfg.mkdir()
    hroot = tmp_path / "home"
    (hroot / ".hermes" / "profiles" / "b").mkdir(parents=True)
    (hroot / ".hermes" / "profiles" / "a").mkdir(parents=True)
    (hroot / ".hermes" / "profiles" / ".hidden").mkdir(parents=True)
    log = tmp_path / "cli.log"
    log.touch()
    sh = Shell(cfg, hroot, log)
    try:
        yield sh, cfg, hroot, log
    finally:
        sh.kill()


def calls(log):
    return log.read_text().splitlines()


# ---------------------------------------------------------------------------


def test_hermes_set_order_and_env(env):
    sh, _cfg, _h, log = env
    r = sh.post("/api/frontends/compaction", {
        "targets": ["hermes"], "threshold": 0.5, "enabled": True,
    })
    assert r.status_code == 200
    assert r.text == flask_body(
        {"success": True, "results": {"hermes": [{"success": True, "errors": []}]}}
    )
    # frontends.hermes_set: threshold, enabled, then BOTH unsets — and
    # 'default' POPS HERMES_HOME (frontends._hermes_env).
    assert calls(log) == [
        "HOME=<<UNSET>> | config | set | compression.threshold | 0.5",
        "HOME=<<UNSET>> | config | set | compression.enabled | true",
        "HOME=<<UNSET>> | config | unset | compression.threshold_tokens",
        "HOME=<<UNSET>> | config | unset | compression.threshold_tokens_cap",
    ]


def test_threshold_clamps_and_renders_like_python(env):
    sh, _cfg, _h, log = env
    r = sh.post("/api/frontends/compaction", {"threshold": 1})  # int 1 -> float
    assert r.status_code == 200
    assert json.loads(r.text)["results"]["hermes"][0]["success"] is True
    assert calls(log) == [
        "HOME=<<UNSET>> | config | set | compression.threshold | 0.95",
        "HOME=<<UNSET>> | config | unset | compression.threshold_tokens",
        "HOME=<<UNSET>> | config | unset | compression.threshold_tokens_cap",
    ]


def test_apply_all_visits_profile_dirs_dots_excluded(env):
    sh, _cfg, _h, log = env
    r = sh.post("/api/frontends/compaction",
                {"targets": ["hermes", "vcc"], "apply_all": True, "active": True})
    assert r.status_code == 200
    body = json.loads(r.text)
    assert body["success"] is True
    # F.hermes_profiles() lists every dir but the route drops dot-dirs:
    # 'default', then the sorted non-dot dirs.
    assert len(body["results"]["hermes"]) == 3
    assert len(body["results"]["vcc"]) == 3
    # 'default' POPS HERMES_HOME; each named profile pins it under the
    # FRONTENDS root (<HOME>/.hermes/profiles/<name>), sorted order:
    pinned = [c for c in calls(log) if "| set | context.engine |" in c]
    assert len(pinned) == 3
    assert pinned[0].startswith("HOME=<<UNSET>>")
    for want, line in zip(["a", "b"], pinned[1:]):
        home = line.split(" | ")[0].split("=", 1)[1]
        assert home.endswith(f"/.hermes/profiles/{want}")


def test_vcc_toggles(env):
    sh, _cfg, _h, log = env
    r = sh.post("/api/frontends/compaction", {
        "targets": ["vcc"], "active": False, "idle_compaction": True,
        "cold_cache_prune": False, "profile": "a",
    })
    assert r.status_code == 200
    assert json.loads(r.text)["success"] is True
    lines = calls(log)
    assert lines == [
        "HOME=" + str(_h) + "/.hermes/profiles/a | config | set | context.engine | compressor",
        "HOME=" + str(_h) + "/.hermes/profiles/a | config | set | context.vcc.idle_compaction | true",
        "HOME=" + str(_h) + "/.hermes/profiles/a | config | set | context.vcc.cold_cache_prune | false",
    ]


def test_unconvertible_threshold_is_answered_not_raised(env):
    sh, _cfg, _h, log = env
    r = sh.post("/api/frontends/compaction", {"threshold": "oops"})
    assert r.status_code == 200
    body = json.loads(r.text)
    assert body["success"] is False
    assert calls(log) == []  # float() raises before ANY CLI call


def test_unported_target_relays_whole(env):
    sh, _cfg, _h, log = env
    r = sh.post("/api/frontends/compaction", {"targets": ["hermes", "aider"]})
    # dead backend -> relay fails; and NOTHING ran locally, so the aider
    # half was never half-applied by the shell.
    assert r.status_code >= 500
    assert calls(log) == []


def test_vcc_profiles_compressor_policy_file(env):
    sh, cfg, hroot, log = env
    (hroot / ".hermes" / "config.yaml").write_text("x: 1\n")
    r = sh.post("/api/hermes/profiles/vcc", {"engine": "compressor"})
    assert r.status_code == 200
    body = json.loads(r.text)
    assert body == {
        "engine": "compressor", "success": True, "total": 1, "updated": 1,
        "results": {"default": {"note": "", "ok": True}},
    }
    # installer semantics: HERMES_HOME pinned to the profile home (root for
    # 'default'), unlike the compaction family.
    assert calls(log) == [
        f"HOME={hroot}/.hermes | config | set | context.engine | compressor",
    ]
    pf = cfg / "platform.json"
    # json.dump(indent=4): no trailing newline, key appended.
    assert pf.read_text() == json.dumps({"vcc_auto_engine": ""},
                                        indent=4, ensure_ascii=True)


def test_vcc_profiles_vcc_copies_then_sets(env):
    sh, cfg, hroot, log = env
    hermes = hroot / ".hermes"
    (hermes / "config.yaml").write_text("x: 1\n")
    donor = hermes / "plugins" / "vcc-anything"
    donor.mkdir(parents=True)
    (donor / "plugin.yaml").write_text("name: vcc\n")
    r = sh.post("/api/hermes/profiles/vcc", {"engine": "vcc"})
    assert r.status_code == 200
    body = json.loads(r.text)
    # 'default' IS the donor home -> already installed (installer.py's
    # vcc_plugin_dir check on the target itself).
    assert body["results"]["default"]["ok"] is True
    assert body["results"]["default"]["note"] == "already installed"
    assert calls(log) == [
        f"HOME={hroot}/.hermes | config | set | context.engine | vcc",
    ]
    assert json.loads((cfg / "platform.json").read_text())["vcc_auto_engine"] == "vcc"


def test_vcc_profiles_bad_engine_400(env):
    sh, cfg, _h, log = env
    r = sh.post("/api/hermes/profiles/vcc", {"engine": "both"})
    assert r.status_code == 400
    assert json.loads(r.text)["message"] == "engine must be 'vcc' or 'compressor'"
    assert calls(log) == []
    assert not (cfg / "platform.json").exists()
