"""Phase E.9: the Basalt card, answered by the shell.

  GET  /api/basalt/options        basalt_options_get   (pack + options + schema)
  POST /api/basalt/options        basalt_options_set   (store save, indent=2 bytes)
  GET  /api/basalt/bench/results  basalt_bench_results (archive, report popped)
  POST /api/basalt/bench/apply    basalt_bench_apply   (result options -> store)
  POST /api/basalt/opencode       basalt_opencode_register (Linux: the 400)

The fixture pins HOME at a temp tree that carries a fake installed Basalt
(~/basalt/bin/basalt), one downloaded pack (~/basalt/models/<pack>) and two
benchmark archives under ~/logs/basalt-bench. The backend origin is a dead
port: anything the shell answers here answers LOCALLY, and the drift guard
below proves the Rust catalog copy equals installer.MEDIA_MODELS['basalt'].

Byte-parity rules are the standing ones: responses compared as raw bytes
(jsonify = sort_keys, separators (",", ":"), ensure_ascii, trailing newline);
the options store compared as json.dumps(indent=2) with NO trailing newline.
"""

import ast
import json
import os
import socket
import subprocess

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")


def flask_body(payload) -> str:
    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    )


class Shell:
    """Release `manager shell` on a spare port, HOME = a temp basalt tree."""

    def __init__(self, home):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_DRM_DIR", "HERMES_HOME", "OPENCODE_CONFIG"):
            env.pop(k, None)
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        env["BACKEND_ORIGIN"] = f"http://127.0.0.1:{dead.getsockname()[1]}"
        dead.close()
        env["LLM_MANAGER_CONFIG_DIR"] = str(home)   # harmless: none of these routes read it
        env["SHELL_PORT"] = str(self.port)
        env["SHELL_HOST"] = "127.0.0.1"
        env["STATIC_DIR"] = os.path.join(REPO, "frontend", "out")
        env["MANAGER_REPO_DIR"] = REPO
        env["HOME"] = str(home)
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
        return requests.get(f"http://127.0.0.1:{self.port}{path}", timeout=5)

    def post(self, path, payload):
        return requests.post(
            f"http://127.0.0.1:{self.port}{path}", json=payload, timeout=5
        )

    def kill(self):
        self.proc.kill()


@pytest.fixture()
def home(tmp_path):
    """Temp HOME with an installed Basalt + one pack + two bench archives."""
    bdir = tmp_path / "basalt"
    (bdir / "bin").mkdir(parents=True)
    exe = bdir / "bin" / "basalt"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    (bdir / "models").mkdir()
    (bdir / "models" / "Qwen4-35B-A3B-NVFP4.basalt").write_bytes(b"x")
    # seed the options store the way a previous save left it
    (bdir / "basalt_models.json").write_text(
        json.dumps({"Qwen3.8-FN-UD-IQ2_XS.basalt": {"kv": "int8"}}, indent=2)
    )
    bench = tmp_path / "logs" / "basalt-bench"
    bench.mkdir(parents=True)
    (bench / "20260101-120000_qwen4.json").write_text(json.dumps({
        "model": "Qwen4-35B-A3B-NVFP4.basalt",
        "options": {"kv": "q4_0", "spec": 4},
        "decode_tps": 116.3,
        "report": {"huge": "detail stays in the file"},
    }, indent=1))
    (bench / "20260102-030405_fn.json").write_text(json.dumps({
        "model": "Qwen3.8-FN-UD-IQ2_XS.basalt",
        "options": {"kv": "int8"},
        "decode_tps": 40.1,
    }, indent=1))
    return tmp_path


def test_options_get_is_byte_identical(home):
    sh = Shell(home)
    try:
        r = sh.get("/api/basalt/options?model=qwen4-35b-a3b")
        assert r.status_code == 200
        expected = {
            "success": True,
            "model_file": "Qwen4-35B-A3B-NVFP4.basalt",
            "options": {},
            "schema": _python_option_schema(),
            "opencode_supported": False,  # this suite runs on Linux/Windows alike
        }
        assert r.content == flask_body(expected).encode()
    finally:
        sh.kill()


def _python_option_schema():
    """Read the schema straight from basalt_tools.py — the response must carry
    the PYTHON module's schema, not a Rust transcription of it."""
    import importlib.util
    import sys
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    spec = importlib.util.spec_from_file_location(
        "basalt_tools", os.path.join(REPO, "basalt_tools.py"))
    bt = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bt)
    return bt.OPTION_SCHEMA


def test_options_get_unknown_model(home):
    sh = Shell(home)
    try:
        r = sh.get("/api/basalt/options?model=nope")
        assert r.status_code == 400
        assert r.content == flask_body(
            {"success": False, "message": "unknown Basalt model: nope"}).encode()
    finally:
        sh.kill()


def test_options_post_writes_python_identical_bytes(home):
    sh = Shell(home)
    try:
        r = sh.post("/api/basalt/options", {
            "model": "qwen4-35b-a3b",
            "options": {"max-context": "16384", "grammar": "on", "kv": "",
                        "spec": 2.9},
        })
        assert r.status_code == 200
        expected = {
            "success": True,
            "options": {"max-context": 16384, "grammar": "on", "spec": 2},
            "message": "Saved: used at the next Start and benchmark",
        }
        assert r.content == flask_body(expected).encode()
        at_rest = json.dumps({
            "Qwen3.8-FN-UD-IQ2_XS.basalt": {"kv": "int8"},
            "Qwen4-35B-A3B-NVFP4.basalt": {"max-context": 16384, "grammar": "on",
                                           "spec": 2},
        }, indent=2)
        written = (home / "basalt" / "basalt_models.json").read_text()
        assert written == at_rest          # exact bytes, no trailing newline
    finally:
        sh.kill()


def test_options_post_bad_value_is_400_and_no_write(home):
    sh = Shell(home)
    before = (home / "basalt" / "basalt_models.json").read_text()
    try:
        r = sh.post("/api/basalt/options",
                    {"model": "qwen4-35b-a3b", "options": {"kv": "q99"}})
        assert r.status_code == 400
        assert r.content == flask_body({"success": False, "message": (
            "kv: one of int8, q4_0, k8v4, k8v5, nvfp4, fp16, fp8")}).encode()
        assert (home / "basalt" / "basalt_models.json").read_text() == before
    finally:
        sh.kill()


def test_bench_results_lists_newest_first_without_report(home):
    sh = Shell(home)
    try:
        r = sh.get("/api/basalt/bench/results")
        assert r.status_code == 200
        expected = {"success": True, "results": [
            {"id": "20260102-030405_fn", "model": "Qwen3.8-FN-UD-IQ2_XS.basalt",
             "options": {"kv": "int8"}, "decode_tps": 40.1},
            {"id": "20260101-120000_qwen4", "model": "Qwen4-35B-A3B-NVFP4.basalt",
             "options": {"kv": "q4_0", "spec": 4}, "decode_tps": 116.3},
        ]}
        assert r.content == flask_body(expected).encode()
    finally:
        sh.kill()


def test_bench_apply_saves_the_run_options(home):
    sh = Shell(home)
    try:
        r = sh.post("/api/basalt/bench/apply", {"id": "20260101-120000_qwen4"})
        assert r.status_code == 200
        assert r.content == flask_body({
            "success": True,
            "options": {"kv": "q4_0", "spec": 4},
            "message": "Options of this run saved for Qwen4-35B-A3B-NVFP4.basalt",
        }).encode()
        store = json.loads((home / "basalt" / "basalt_models.json").read_text())
        assert store["Qwen4-35B-A3B-NVFP4.basalt"] == {"kv": "q4_0", "spec": 4}
    finally:
        sh.kill()


def test_bench_apply_unknown_or_unsafe_id_is_404(home):
    sh = Shell(home)
    try:
        for rid in ("nope", "../evil", ""):
            r = sh.post("/api/basalt/bench/apply", {"id": rid})
            assert r.status_code == 404, rid
            assert r.content == flask_body(
                {"success": False, "message": "unknown benchmark run"}).encode()
    finally:
        sh.kill()


def test_opencode_answers_the_windows_only_400(home):
    if os.name == "nt":
        pytest.skip("the Windows box covers the success path; Linux proves the gate")
    sh = Shell(home)
    try:
        r = sh.post("/api/basalt/opencode", {"model": "qwen4-35b-a3b"})
        assert r.status_code == 400
        assert r.content == flask_body(
            {"success": False,
             "message": "OpenCode registration is available on Windows"}).encode()
    finally:
        sh.kill()


def test_rust_catalog_copies_installer_media_models_basalt(home):
    """The drift guard: the Rust BASALT_MODELS copy must answer exactly the
    slugs installer.MEDIA_MODELS['basalt'] carries — same set, same pack
    file per slug (model_file in the GET is the pack from files[-1][2])."""
    tree = ast.parse(open(os.path.join(REPO, "installer.py"), encoding="utf-8").read())
    models = None
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "MEDIA_MODELS" for t in node.targets):
            models = ast.literal_eval(node.value).get("basalt", {})
    assert models, "installer.py has no MEDIA_MODELS['basalt']"

    sh = Shell(home)
    try:
        for slug, cfg in models.items():
            r = sh.get(f"/api/basalt/options?model={slug}")
            assert r.status_code == 200, slug
            want = cfg["files"][-1][2]
            got = json.loads(r.content)["model_file"]
            assert got == want, f"{slug}: rust {got} != python {want}"
        # a slug the catalog does NOT carry must be unknown to both sides
        r = sh.get("/api/basalt/options?model=__definitely_not_a_pack__")
        assert r.status_code == 400
    finally:
        sh.kill()
