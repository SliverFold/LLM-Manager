"""Phase Q.7 contract: naming a card and restarting the gateway, in the shell.

  POST /api/gateway/name               app.py:9341  gateway_name_set
  POST /api/installer/gateway/restart  app.py:19664 restart_hermes_gateway

Both ride MANAGER_MODEL_ACCESS_OWNER=shell — the flag that already decides who
speaks for the gateway table — and without it both routes relay byte-for-byte,
because the card table and the route table may only have one writer.

Harness note: this is the E.1 shape (temp config tree, throwaway port), not the
D-phase live-backend shape. `/api/gateway/name` WRITES services.json; a POST
through the deployed :3000 would rename a real card on j's dashboard. The fake
backend is there for two jobs: to prove the relay (its 418 comes back untouched),
and to answer `/api/gateway/routes-changed`, whose `scheduled` verdict is what
the route reports as `bounce`.

What is pinned:

  * the flag: off means both routes relay, and the card table is untouched;
  * the three refusals, byte for byte, and that a refusal writes NOTHING;
  * the order the route decides in — the two 400s come before the route table
    is read, so a reserved name is refused whatever the gateway is running;
  * the file the shell leaves: python's `json.dumps(..., indent=4,
    ensure_ascii=False)` of the whole card table, which app.py then reads back;
  * the answer body — Flask bytes (sorted keys, tight separators, ensure_ascii,
    trailing \\n) — including `derived` (the card's own model slugged) and
    `internal` (`svc-<key>`);
  * `bounce` is the BACKEND's answer to the bell, so `bounce: false` is a real
    verdict (the debounce folded the ring), not a failure;
  * app.py's own route, run against the same card table, produces the same body
    — it is the oracle, not a second guess;
  * a card that is not a mapping crashes with python's exception class in the
    500 body, which depends on WHERE it crashes: in the taken-name walk
    (AttributeError on `.get`) or on the write (TypeError on item assignment);
  * a body that is not JSON belongs to Flask (its error page is not reproduced),
    so the shell hands that request over;
  * the restart spawns exactly `hermes gateway restart` and says python's words.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_q7.py
"""
import copy
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

requests = pytest.importorskip("requests")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO, "target", "release", "manager")
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "LLM-Manager"))

NAME_ROUTE = "/api/gateway/name"
RESTART_ROUTE = "/api/installer/gateway/restart"

CARDS = {
    "alpha": {"name": "Alpha", "port": 46001, "model": "Qwen3.8-Flash-Next IQ3_S",
              "gateway_name": "main"},
    "beta": {"name": "Beta", "port": 46002, "model": "gpt-oss 120b"},
}


def flask_body(payload) -> str:
    """What Flask's jsonify puts on the wire (the responder the shell uses)."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True) + "\n"


def py_file(payload) -> str:
    """What app.py's `_write_json_atomic(..., indent=4, ensure_ascii=False)`
    writes for this payload — the bytes app.py will read back."""
    return json.dumps(payload, indent=4, ensure_ascii=False)


class Backend(BaseHTTPRequestHandler):
    """The app.py half of the harness: records every ring and answers it with
    the verdict the shell must pass through."""

    protocol_version = "HTTP/1.1"

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        path = self.path.split("?")[0]
        self.server.seen.append((path, body, self.headers.get("Content-Type")))
        if path == "/api/gateway/routes-changed":
            return self._send(200, flask_body({
                "success": True,
                "scheduled": self.server.scheduled,
                "reason": json.loads(body or b"{}").get("reason", ""),
            }))
        return self._send(418, flask_body({"success": False, "message": "stub"}))

    def do_GET(self):
        if self.path.startswith("/api/authorize"):
            return self._send(200, b'{"success": true, "scope": "control"}')
        return self._send(404, flask_body({"success": False}))

    def _send(self, code, body):
        body = body.decode() if isinstance(body, bytes) else body
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *a):
        pass


class Shell:
    """`manager shell` on a throwaway port over a throwaway config tree."""

    def __init__(self, root, gateway_owner=True, cards=CARDS, path_dir=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        self.root = root
        self.cfg = root / "config"
        self.cfg.mkdir(parents=True, exist_ok=True)
        (self.cfg / "services.json").write_text(json.dumps(cards), encoding="utf-8")

        self.backend = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
        self.backend.seen = []
        self.backend.scheduled = True
        threading.Thread(target=self.backend.serve_forever, daemon=True).start()
        self.bport = self.backend.server_address[1]

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()

        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT",
                  "MANAGER_MODEL_ACCESS_OWNER", "MANAGER_GATEWAY_OWNER"):
            env.pop(k, None)
        env.update({
            "SHELL_HOST": "127.0.0.1",
            "SHELL_PORT": str(self.port),
            "BACKEND_ORIGIN": f"http://127.0.0.1:{self.bport}",
            "LLM_MANAGER_CONFIG_DIR": str(self.cfg),
            "MANAGER_REPO_DIR": str(root),
        })
        if gateway_owner:
            env["MANAGER_MODEL_ACCESS_OWNER"] = "shell"
        if path_dir is not None:
            env["PATH"] = f"{path_dir}:/usr/bin:/bin"
        self.log = open(os.devnull, "w")
        self.proc = subprocess.Popen([BIN, "shell"], env=env, cwd=REPO,
                                     stdout=self.log, stderr=self.log)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"shell exited early (rc={self.proc.returncode})")
            try:
                if requests.get(f"http://127.0.0.1:{self.port}/.shell/info", timeout=1).ok:
                    return
            except requests.RequestException:
                time.sleep(0.15)
        self.close()
        raise RuntimeError("shell did not come up on its port")

    def post(self, path, payload=None, **kw):
        return requests.post(f"http://127.0.0.1:{self.port}{path}",
                             json=payload if payload is not None else {}, timeout=30, **kw)

    def services(self):
        return json.loads((self.cfg / "services.json").read_text(encoding="utf-8"))

    def rings(self):
        return [b for (p, b, _ct) in self.backend.seen
                if p == "/api/gateway/routes-changed"]

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.log.close()
        self.backend.shutdown()
        self.backend.server_close()


@pytest.fixture()
def shell(tmp_path):
    s = Shell(tmp_path / "on")
    try:
        yield s
    finally:
        s.close()


# --- the flag ---------------------------------------------------------------

def test_without_the_flag_both_routes_relay_untouched(tmp_path):
    s = Shell(tmp_path / "off", gateway_owner=False)
    try:
        r = s.post(NAME_ROUTE, {"card": "alpha", "name": "renamed"})
        # The stub answers every other POST with 418; getting its body back is
        # the proof the shell did not answer this one itself.
        assert r.status_code == 418, r.text
        assert r.text == flask_body({"success": False, "message": "stub"})
        posted = [b for (p, b, _ct) in s.backend.seen if p == NAME_ROUTE]
        assert posted and json.loads(posted[0]) == {"card": "alpha", "name": "renamed"}
        assert s.services() == CARDS, "a relay must not touch the card table"

        r = s.post(RESTART_ROUTE)
        assert r.status_code == 418, r.text
        assert [p for (p, _b, _ct) in s.backend.seen if p == RESTART_ROUTE]
    finally:
        s.close()


# --- the refusals -----------------------------------------------------------

@pytest.mark.parametrize("card", ["nope", "", "  spaced  "])
def test_an_unknown_card_is_a_404(shell, card):
    r = shell.post(NAME_ROUTE, {"card": card, "name": "x"})
    assert r.status_code == 404, r.text
    assert r.text == flask_body(
        {"success": False, "message": f"No such service: {card.strip()}"})
    assert shell.services() == CARDS
    assert not shell.rings(), "a refusal never rings the bell"


@pytest.mark.parametrize("name", ["svc-alpha", "cloud-openrouter", "SVC shout", "Cloud-Y"])
def test_the_internal_prefixes_are_refused(shell, name):
    r = shell.post(NAME_ROUTE, {"card": "beta", "name": name})
    assert r.status_code == 400, r.text
    assert json.loads(r.text)["message"] == (
        "svc- and cloud- are reserved for the internal routes; "
        "use a plain name like main."
    )
    assert shell.services() == CARDS, "a refusal must not write"


def test_the_prefix_rule_is_a_hyphen_rule_not_a_word(shell):
    """`cloud_x` is accepted: python tests `slug.startswith('cloud-')` and the
    slug keeps underscores. Refusing it would reject a name app.py allows."""
    r = shell.post(NAME_ROUTE, {"card": "beta", "name": "CLOUD_x"})
    assert r.status_code == 200, r.text
    assert r.json()["name"] == "cloud_x"
    assert shell.services()["beta"]["gateway_name"] == "cloud_x"


def test_a_name_with_nothing_usable_left_is_its_own_400(shell):
    r = shell.post(NAME_ROUTE, {"card": "beta", "name": "———"})
    assert r.status_code == 400, r.text
    assert json.loads(r.text)["message"] == "That name has no usable characters."
    assert shell.services() == CARDS


def test_a_name_that_is_already_a_route_is_a_409(shell):
    # `main` is alpha's saved alias; beta may not take it.
    r = shell.post(NAME_ROUTE, {"card": "beta", "name": "Main"})
    assert r.status_code == 409, r.text
    assert json.loads(r.text)["message"] == (
        '"main" is already a route here. Two models with one name would '
        "split traffic between them."
    )
    assert shell.services() == CARDS


def test_an_unaliased_cards_derived_name_is_taken(shell):
    # beta has no alias, so python's `gateway_name or model or key` reaches its
    # model: that route name belongs to beta even though beta is stopped.
    r = shell.post(NAME_ROUTE, {"card": "alpha", "name": "gpt-oss-120b"})
    assert r.status_code == 409, r.text
    assert json.loads(r.text)["message"].startswith('"gpt-oss-120b" is already')


def test_an_aliased_card_frees_its_own_derived_name(shell):
    # ... and the same `or` chain means alpha's `main` alias hides alpha's model
    # name, so beta may take it. Pinning both halves keeps the chain, not just
    # the refusal, under test.
    r = shell.post(NAME_ROUTE, {"card": "beta", "name": "qwen3.8-flash-next-iq3_s"})
    assert r.status_code == 200, r.text
    cards = copy.deepcopy(CARDS)
    cards["beta"]["gateway_name"] = "qwen3.8-flash-next-iq3_s"
    assert shell.services() == cards


def test_a_card_may_keep_the_name_it_already_has(shell):
    """python excludes the card being renamed from the taken set, so `main` is
    free for alpha and the file comes back unchanged."""
    r = shell.post(NAME_ROUTE, {"card": "alpha", "name": "main"})
    assert r.status_code == 200, r.text
    assert shell.services() == CARDS


# --- the write --------------------------------------------------------------

def test_a_plain_name_is_stored_and_the_file_is_pythons_bytes(shell):
    r = shell.post(NAME_ROUTE, {"card": "beta", "name": "  My Beta Card!!  "})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/json"
    body = r.json()
    assert (body["card"], body["name"]) == ("beta", "my-beta-card")
    assert body["derived"] == "gpt-oss-120b", "derived is the card's OWN model"
    assert body["internal"] == "svc-beta"
    assert body["bounce_reason"] == "gateway name for beta"

    cards = copy.deepcopy(CARDS)
    cards["beta"]["gateway_name"] = "my-beta-card"
    assert (shell.cfg / "services.json").read_text(encoding="utf-8") == py_file(cards)


def test_an_empty_name_pops_the_key(shell):
    r = shell.post(NAME_ROUTE, {"card": "alpha", "name": ""})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == ""
    assert body["derived"] == "qwen3.8-flash-next-iq3_s"
    cards = copy.deepcopy(CARDS)
    del cards["alpha"]["gateway_name"]
    assert shell.services() == cards


def test_a_missing_name_key_clears_the_same_way(shell):
    """python reads `str(body.get('name') or '')`, so an absent key and an empty
    one are the same request."""
    r = shell.post(NAME_ROUTE, {"card": "alpha"})
    assert r.status_code == 200, r.text
    assert "gateway_name" not in shell.services()["alpha"]


# --- the bell ---------------------------------------------------------------

def test_the_bounce_verdict_is_the_backends(shell):
    shell.backend.scheduled = True
    r = shell.post(NAME_ROUTE, {"card": "beta", "name": "beta2"})
    assert r.status_code == 200, r.text
    assert r.json()["bounce"] is True
    assert json.loads(shell.rings()[-1]) == {"reason": "gateway name for beta"}

    # A folded ring is an ANSWER, not a failure: python's route says
    # bounce=false in exactly this case, and the name is still saved.
    shell.backend.scheduled = False
    r = shell.post(NAME_ROUTE, {"card": "beta", "name": "beta3"})
    assert r.status_code == 200, r.text
    assert r.json()["bounce"] is False
    assert shell.services()["beta"]["gateway_name"] == "beta3"


def test_clearing_a_name_rings_the_bell_too(shell):
    shell.post(NAME_ROUTE, {"card": "alpha", "name": ""})
    assert json.loads(shell.rings()[-1]) == {"reason": "gateway name for alpha"}


# --- app.py as the oracle ---------------------------------------------------

def py_oracle(tmp_path, monkeypatch, cards=CARDS):
    """app.py's own route over the same card table. The gateway probes and the
    debounced sync are replaced by the harness's verdicts: no proxy, no thread,
    and no chance either side reads the real config tree. Same stack
    tests/test_gateway_names.py builds, plus the config write."""
    appmod = pytest.importorskip("app")
    cfg = tmp_path / "pyconfig"
    cfg.mkdir()
    (cfg / "services.json").write_text(json.dumps(cards), encoding="utf-8")
    monkeypatch.setattr(appmod, "CONFIG_DIR", cfg)
    monkeypatch.setattr(appmod, "CONFIG_FILE", cfg / "services.json")
    monkeypatch.setattr(appmod, "SERVICES", copy.deepcopy(cards))
    monkeypatch.setattr(appmod, "_cloud_load", lambda: {})
    # No card is running here, so the live half of the taken-name set is empty
    # on both sides — and nothing reaches for a real socket to find that out.
    monkeypatch.setattr(appmod, "_port_listening", lambda port, ttl=30: False)
    monkeypatch.setattr(appmod.installer, "_port_listening", lambda port, ttl=0: False)

    verdict = {"scheduled": True}

    def routes_changed(reason=""):
        return verdict["scheduled"], reason

    monkeypatch.setattr(appmod, "_litellm_routes_may_have_changed", routes_changed)
    appmod.verdict = verdict
    appmod.py_cfg = cfg
    return appmod


def py_route(appmod, payload, content_type="application/json"):
    return appmod.app.test_client().post(
        NAME_ROUTE, data=json.dumps(payload), content_type=content_type)


def test_the_shells_body_is_pythons_body(shell, tmp_path, monkeypatch):
    appmod = py_oracle(tmp_path, monkeypatch)
    for payload in ({"card": "beta", "name": "Beta Two"},
                    {"card": "alpha", "name": ""},
                    {"card": "beta", "name": "svc-nope"},
                    {"card": "beta", "name": "main"},
                    {"card": "beta", "name": "gpt-oss-120b"},
                    {"card": "ghost", "name": "x"}):
        pr = py_route(appmod, payload)
        sr = shell.post(NAME_ROUTE, payload)
        label = payload
        assert sr.status_code == pr.status_code, (label, pr.get_data(as_text=True), sr.text)
        theirs = json.loads(pr.get_data(as_text=True))
        mine = json.loads(sr.text)
        if isinstance(theirs, dict) and "bounce" in theirs:
            assert mine["bounce"] == appmod.verdict["scheduled"], label
            theirs = {k: v for k, v in theirs.items() if k != "bounce"}
            mine = {k: v for k, v in mine.items() if k != "bounce"}
        else:
            assert "bounce" not in mine, label
            assert sr.text == pr.get_data(as_text=True), label
        assert mine == theirs, label


def test_bounce_false_matches_pythons_bounce_false(shell, tmp_path, monkeypatch):
    appmod = py_oracle(tmp_path, monkeypatch)
    appmod.verdict["scheduled"] = False
    shell.backend.scheduled = False
    pr = py_route(appmod, {"card": "beta", "name": "beta2"})
    sr = shell.post(NAME_ROUTE, {"card": "beta", "name": "beta2"})
    assert json.loads(pr.get_data(as_text=True))["bounce"] is False
    assert json.loads(sr.text)["bounce"] is False, sr.text


def test_a_card_that_is_not_a_mapping_crashes_where_python_crashes(tmp_path, monkeypatch):
    """The class in the 500 body depends on WHERE it breaks. Renaming a dict
    card walks the whole table, so a broken card dies on `.get` there; renaming
    the broken card itself skips it in the walk and dies on item assignment."""
    cards = dict(CARDS, broken=["not", "a", "card"])
    s = Shell(tmp_path / "broken", cards=cards)
    try:
        appmod = py_oracle(tmp_path, monkeypatch, cards)
        for payload in ({"card": "beta", "name": "fresh"},
                        {"card": "broken", "name": "fresh"},
                        {"card": "broken", "name": ""}):
            pr = py_route(appmod, payload)
            sr = s.post(NAME_ROUTE, payload)
            assert pr.status_code == 500, (payload, pr.get_data(as_text=True))
            assert sr.status_code == 500, (payload, sr.text)
            assert json.loads(sr.text) == json.loads(pr.get_data(as_text=True)), (
                payload, sr.text)
            assert sr.text == pr.get_data(as_text=True), payload
    finally:
        s.close()


def test_a_body_that_is_not_json_belongs_to_flask(shell, tmp_path, monkeypatch):
    """app.py reads `request.json`; werkzeug raises on a non-JSON body and Flask
    answers with its own HTML page. The shell does not reproduce that page, so
    it hands the request over — the stub's 418 is the proof."""
    r = requests.post(f"http://127.0.0.1:{shell.port}{NAME_ROUTE}", data="not json",
                      headers={"Content-Type": "text/plain"}, timeout=30)
    assert r.status_code == 418, r.text
    assert shell.services() == CARDS, "the request never reached the write"
    appmod = py_oracle(tmp_path, monkeypatch)
    pr = py_route(appmod, "not json", content_type="text/plain")
    assert pr.status_code != 200, pr.get_data(as_text=True)


# --- the gateway restart ----------------------------------------------------

def stub_bin_dir(tmp_path):
    """A `hermes` on PATH that records what it was asked for. Restarting the
    REAL gateway from a test would knock j's chat off the box, so the shell is
    started with PATH pointed at this instead."""
    d = tmp_path / "bin"
    d.mkdir()
    log = tmp_path / "restart.log"
    p = d / "hermes"
    p.write_text(f'#!/bin/bash\necho "$@" >> "{log}"\n')
    p.chmod(0o755)
    return d, log, p


def test_restart_spawns_what_python_spawns_and_says_pythons_words(tmp_path, monkeypatch):
    d, log, bin_path = stub_bin_dir(tmp_path)
    s = Shell(tmp_path / "restart", path_dir=d)
    try:
        r = s.post(RESTART_ROUTE)
        assert r.status_code == 200, r.text
        argv = ""
        for _ in range(40):
            argv = log.read_text(encoding="utf-8") if log.exists() else ""
            if argv.strip():
                break
            time.sleep(0.25)
        assert argv.split() == ["gateway", "restart"], argv

        # The oracle: app.py resolving the same stub through shutil.which.
        appmod = py_oracle(tmp_path, monkeypatch)
        monkeypatch.setenv("PATH", f"{d}:/usr/bin:/bin")
        assert appmod._hermes_bin() == str(bin_path)
        pr = appmod.app.test_client().post(RESTART_ROUTE, json={})
        assert pr.status_code == 200, pr.get_data(as_text=True)
        assert r.text == pr.get_data(as_text=True), r.text
    finally:
        s.close()


def test_the_restart_answer_is_exactly_pythons_message(tmp_path, monkeypatch):
    """The em dash in the success message is the part that goes wrong: Flask
    escapes it as \\u2014 on the wire and so must the shell."""
    d, _log, bin_path = stub_bin_dir(tmp_path)
    appmod = py_oracle(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", f"{d}:/usr/bin:/bin")
    pr = appmod.app.test_client().post(RESTART_ROUTE, json={})
    body = pr.get_data(as_text=True)
    assert "\\u2014" in body, body
    s = Shell(tmp_path / "msg", path_dir=d)
    try:
        assert s.post(RESTART_ROUTE).text == body
    finally:
        s.close()
