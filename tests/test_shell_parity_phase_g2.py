"""Phase G.2: the updater read-side, answered by the shell.

  GET /api/updater/check          git-shape comparison + release feed
  GET /api/updater/rollback-info  newest pre-update commit != HEAD

The oracle is the REAL Flask route: the clone's app.py module imported
with REPO_DIR / UPDATE_HISTORY_FILE pointed at a throwaway git fixture,
answered through app.test_client(). Both sides run their own git in the
same fixture; responses compared as RAW BYTES.

The release-shape SUCCESS path needs GitHub, so the hermetic half covers
the failure path (unreachable slug -> 502 with the same shape) plus the
up_to_date comparison; the fetch plumbing itself is exercised live by the
smoke step, not by CI.
"""

import json
import os
import socket
import subprocess
import sys

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")

GIT_ENV = dict(
    os.environ,
    GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
    GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t",
    GIT_AUTHOR_DATE="2026-01-01T00:00:00+00:00",
    GIT_COMMITTER_DATE="2026-01-01T00:00:00+00:00",
)


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV,
                          capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def grepo(tmp_path):
    """A checkout tracking a local bare origin: main, then upstream moves."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)],
                   env=GIT_ENV, check=True, capture_output=True)
    work = tmp_path / "work"
    work.mkdir()
    git("init", "-b", "main", cwd=work)
    (work / "VERSION").write_text("0.5.700\n")
    (work / "README.md").write_text("# manager\n")
    git("add", ".", cwd=work)
    git("commit", "-m", "baseline", cwd=work)
    (work / "a.txt").write_text("one\n")
    git("add", ".", cwd=work)
    git("commit", "-m", "add feature x", cwd=work)
    git("remote", "add", "origin", str(origin), cwd=work)
    git("push", "-u", "origin", "main", cwd=work)

    side = tmp_path / "side"
    subprocess.run(["git", "clone", str(origin), str(side)],
                   env=GIT_ENV, check=True, capture_output=True)
    return {"origin": origin, "work": work, "side": side}


def advance_upstream(fx, n=1):
    for i in range(n):
        (fx["side"] / f"u{i}.txt").write_text(f"upstream {i}\n")
        git("add", ".", cwd=fx["side"])
        git("commit", "-m", f"upstream change {i}", cwd=fx["side"])
    git("push", "origin", "main", cwd=fx["side"])


class Shell:
    def __init__(self, repo_dir=None, config_dir=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_REPO_DIR", "MANAGER_DRM_DIR", "HERMES_HOME",
                  "OPENCODE_CONFIG"):
            env.pop(k, None)
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        dead_port = dead.getsockname()[1]
        dead.close()
        env["BACKEND_ORIGIN"] = f"http://127.0.0.1:{dead_port}"
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        if repo_dir is not None:
            env["MANAGER_REPO_DIR"] = str(repo_dir)
        if config_dir is not None:
            env["LLM_MANAGER_CONFIG_DIR"] = str(config_dir)
        log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=log, stderr=log)
        import time
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                requests.get(f"http://127.0.0.1:{self.port}/.shell/info", timeout=1)
                return
            except Exception:
                time.sleep(0.1)
        self.proc.kill()
        raise RuntimeError("shell fixture did not come up")

    def get(self, path):
        return requests.get(f"http://127.0.0.1:{self.port}{path}", timeout=30)

    def kill(self):
        self.proc.kill()


@pytest.fixture()
def oracle(tmp_path, grepo, monkeypatch):
    sys.path.insert(0, REPO)
    app = pytest.importorskip("app")
    monkeypatch.setattr(app, "REPO_DIR", grepo["work"])
    # VERSION_FILE is bound at import time from REPO_DIR — patch it too, or
    # the oracle answers the CLONE's version, not the fixture's
    monkeypatch.setattr(app, "VERSION_FILE", grepo["work"] / "VERSION")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    monkeypatch.setattr(app, "UPDATE_HISTORY_FILE", cfg / "update_history.json")
    return {"app": app, "client": app.app.test_client(), "cfg": cfg, "fx": grepo}


def flask_bytes(resp) -> bytes:
    return resp.get_data()


def test_check_up_to_date_parity(oracle):
    sh = Shell(repo_dir=oracle["fx"]["work"])
    try:
        expected = flask_bytes(oracle["client"].get("/api/updater/check"))
        r = sh.get("/api/updater/check")
        assert r.status_code == 200
        assert r.content == expected
        body = json.loads(expected)
        assert body["success"] is True and body["up_to_date"] is True
        assert body["version"] == "0.5.700"
    finally:
        sh.kill()


def test_check_behind_parity(oracle):
    advance_upstream(oracle["fx"], 2)
    sh = Shell(repo_dir=oracle["fx"]["work"])
    try:
        expected = flask_bytes(oracle["client"].get("/api/updater/check"))
        r = sh.get("/api/updater/check")
        assert r.status_code == 200
        assert r.content == expected
        body = json.loads(expected)
        assert body["up_to_date"] is False and body["behind"] == 2
        assert body["ahead"] == 0
        assert body["commits"][-1] != ""  # real %h %s lines both sides
        assert any("upstream change" in c for c in body["commits"])
        assert len(body["diffstat"]) >= 2
    finally:
        sh.kill()


def test_check_release_shape_unreachable_parity(oracle, monkeypatch):
    # a slug that exists nowhere and an API that cannot answer: the
    # MESSAGE text is transport-specific by design, the shape is not
    git("remote", "set-url", "origin", "http://127.0.0.1:9/none/nowhere.git",
        cwd=oracle["fx"]["work"])
    sh = Shell(repo_dir=oracle["fx"]["work"])
    try:
        expected = flask_bytes(oracle["client"].get("/api/updater/check?shape=release"))
        r = sh.get("/api/updater/check?shape=release")
        assert r.status_code == 502
        py_body, rs_body = json.loads(expected), json.loads(r.content)
        assert py_body["success"] is False and py_body["shape"] == "release"
        assert rs_body["success"] is False and rs_body["shape"] == "release"
        assert rs_body["message"].startswith("GitHub ")
    finally:
        sh.kill()


def test_check_release_force_param(oracle):
    # ?force only changes cache skipping; the response SHAPE must match the
    # unforced call byte-for-byte here (same unreachable feed)
    git("remote", "set-url", "origin", "http://127.0.0.1:9/none/nowhere.git",
        cwd=oracle["fx"]["work"])
    sh = Shell(repo_dir=oracle["fx"]["work"])
    try:
        a = sh.get("/api/updater/check?shape=release&force=1")
        b = sh.get("/api/updater/check?shape=release&force=true")
        assert a.status_code == b.status_code == 502
    finally:
        sh.kill()


def test_rollback_info_parity(oracle):
    fx = oracle["fx"]
    head = git("rev-parse", "HEAD", cwd=fx["work"])
    first = git("rev-parse", "HEAD~1", cwd=fx["work"])
    hist = [
        {"sha": first, "version": "0.5.699", "when": "2026-01-01T00:00:00"},
        {"sha": head, "version": "0.5.700", "when": "2026-01-02T00:00:00"},
    ]
    (oracle["cfg"] / "update_history.json").write_text(json.dumps(hist, indent=2))
    sh = Shell(repo_dir=fx["work"], config_dir=oracle["cfg"])
    try:
        expected = flask_bytes(oracle["client"].get("/api/updater/rollback-info"))
        r = sh.get("/api/updater/rollback-info")
        assert r.status_code == 200
        assert r.content == expected
        body = json.loads(expected)
        # newest entry REVERSED whose sha != HEAD -> the first one
        assert body["available"] is True
        assert body["target"]["sha"] == first
        assert body["commit"] == head[:8] and body["git_checkout"] is True
        assert body["version"] == "0.5.700"
    finally:
        sh.kill()


def test_rollback_info_empty_history(oracle):
    sh = Shell(repo_dir=oracle["fx"]["work"], config_dir=oracle["cfg"])
    try:
        expected = flask_bytes(oracle["client"].get("/api/updater/rollback-info"))
        r = sh.get("/api/updater/rollback-info")
        assert r.status_code == 200
        assert r.content == expected
        body = json.loads(expected)
        assert body["available"] is False and body["target"] is None
    finally:
        sh.kill()
