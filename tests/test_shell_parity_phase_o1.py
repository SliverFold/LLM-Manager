"""O.1 parity: the Cloud card's writes answered by the Rust shell.

  POST /api/cloud/add      app.py l.9995
  POST /api/cloud/remove   app.py l.10020
  POST /api/cloud/set      app.py l.10065
  POST /api/cloud/chat     app.py l.10112

An endpoint is one record in config/cloud.json plus a proxied HTTPS call, so
this family is small in state and deep in edge cases. What has to match:

* The FILE. `_cloud_save` is `json.dumps(endpoints, indent=2) + '\\n'` (NOT the
  indent=4 the services writer uses), ensure_ascii at its default, insertion
  order rather than sorted keys, and the record's own key order (name, base_url,
  api_key, model, added, provider). Mode 0600.
* `_cloud_load`'s filter: a non-dict value in the file is invisible, which also
  means the 12-endpoint ceiling counts only the survivors.
* The field rules: `str(x or '')` (a posted 0/false/[]/{} is ''), `.strip()` in
  Python's whitespace set, truncation in CHARACTERS not bytes, `models/` lost
  only after the [:120] cut, `base_url` validated by `^https?://[^\\s/]+` —
  case-sensitive scheme — and then normalized by `_cloud_norm_base`.
* The preset: an empty base_url and an empty name come from the preset, and the
  preset's LABEL is not truncated at 60; the stored provider is the preset id
  when one matched, otherwise the host lookup on the RAW base.
* The bells, in order: add and remove ring gateway/routes-changed AFTER the
  save, `set` with a harness rings stop-harness for `cloud-<eid>` BEFORE it.
  Each bell records a snapshot of cloud.json as it arrives, so a teardown that
  happens after the write is caught here rather than forgiven.
* `/api/cloud/chat` is a proxy, so the upstream sees both engines: the last 32
  messages, role[:16], content[:16000] (unstripped), max_tokens clamped into
  1..=8192 or absent when `int()` would fail, and an Authorization header only
  when a key is set. Provider failures answer 502 in urllib's own words,
  including a closed port and a non-JSON body, and a `choices` that is a
  string/dict/number answers with the AttributeError/TypeError message Python
  raises inside app.py's own try.

Deliberate, documented drift (asserted nowhere):
* `_CLOUD_PROBE_CACHE` lives in the process that answers the probe GET, which
  stays relayed; these writers only invalidate, so the other side can be up to
  10 s stale about a model list after a card edit.
* A truthy non-scalar `name`/`harness` prints through Python's repr, which the
  shell spells JSON-style; the cases below use numbers, not lists.
* The chat timeout (90 s) is not exercised — waiting a minute and a half for a
  socket nobody closes buys nothing.

Modes: no owner flag — these four routes are shell-side unconditionally, which
`relay_hits` proves. The provider is always this file's own stub, so `chat` is
never a live network call.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_o1.py
"""
import json
import os
import re
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

requests = pytest.importorskip("requests")

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))

# Same app.py, shell binary and oracle harness as the N tests.
from test_shell_parity_phase_n1 import Shell, appmod  # noqa: E402

ROUTES = ["/api/cloud/add", "/api/cloud/remove", "/api/cloud/set",
          "/api/cloud/chat"]

# ── the store ───────────────────────────────────────────────────────────────

EP = {
    "name": "Work OpenAI", "base_url": "https://api.openai.com/v1",
    "api_key": "***", "model": "gpt-x", "added": 1767000000.5,
    "provider": "openai",
}
EP_HARNESS = {
    "name": "Local card", "base_url": "http://127.0.0.1:45999/v1",
    "api_key": "", "model": "svc-card", "added": 1767000001.25,
    "provider": "custom", "chat_harness": "localai",
    "hermes_profile": "parity-not-a-real-profile",
}


def cloud_text(endpoints) -> str:
    """Exactly `_cloud_save`: indent=2 and a trailing newline, insertion order
    kept (which is why the dict order below is part of the fixture)."""
    return json.dumps(endpoints, indent=2) + "\n"


SEED_ONE = cloud_text({"c-one": EP})
SEED_TWO = cloud_text({"c-one": EP, "c-two": EP_HARNESS})
# A non-dict value: invisible to _cloud_load, so it does not count toward the
# ceiling and must not be copied back out by the next save.
SEED_BROKEN = cloud_text({"c-one": EP, "junk": "not-a-record", "n": 5})


def ceiling(n: int) -> str:
    return cloud_text({f"c-{i}": dict(EP, name=f"E{i}") for i in range(n)})


# ── the upstream the chat proxy dials ───────────────────────────────────────

class Provider(ThreadingHTTPServer):
    """One canned answer per case. Records what it received so both engines'
    trims, clamps and headers are compared at the WIRE, not in the reply."""

    allow_reuse_address = True

    def __init__(self):
        self.status, self.body = 200, b"{}"
        self.seen = []
        super().__init__(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.serve_forever,
                                       kwargs={"poll_interval": 0.02},
                                       daemon=True)
        self.thread.start()

    def script(self, status: int, body):
        self.status = status
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.seen = []

    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    payload = raw.decode("utf-8", "replace")
                srv.seen.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                    "ctype": self.headers.get("Content-Type", ""),
                    "payload": payload,
                })
                self.send_response(srv.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(srv.body)

            def log_message(self, *a):
                pass

        return H

    def port(self) -> int:
        return self.server_address[1]

    def base(self) -> str:
        return f"http://127.0.0.1:{self.port()}/v1"

    def closed_port(self) -> int:
        """A port nothing listens on — urllib and reqwest both refuse it."""
        self.shutdown()
        self.thread.join(timeout=5)
        port = self.port()
        self.server_close()
        return port

    def stop(self):
        self.shutdown()
        self.thread.join(timeout=5)
        self.server_close()


def ep_at(base: str, **over) -> dict:
    return dict(EP, base_url=base, **over)


# ── the engine pair ─────────────────────────────────────────────────────────

MASKS = [
    (re.compile(r'"id": "c[0-9a-f]{8}"'), '"id": "@@ID@@"'),
    (re.compile(r"\bc[0-9a-f]{8}\b"), "@@ID@@"),
    # the file writes it indented, the response compact
    (re.compile(r'"added":\s*-?[0-9]+\.?[0-9]*'), '"added": @@NOW@@'),
]


# the two stores the current Pair seeded, so a message that names the file it
# failed to write ("[Errno 13] Permission denied: .../cloud.json") compares equal
# while still proving both sides named A file and the same errno.
_STORE_PATHS: list[str] = []


def mask(text):
    """Hide each engine's own endpoint id, its own clock and its own store
    path. Key order, indentation, the ceiling message, the provider's payload,
    the errno: all still visible. The `c` + 8 hex form is what both sides
    generate."""
    if text is None:
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    for rx, repl in MASKS:
        text = rx.sub(repl, text)
    for path in _STORE_PATHS:
        text = text.replace(path, "<store>")
    return text


ADDED_RE = re.compile(r'"added":\s*(-?[0-9]+\.?[0-9]*)')


def assert_added_shape(oracle, shell):
    """The mask hides the clock; pin what it hides. The file compare already
    proves the record COUNT and order match, so the stamps are compared by
    position: a record both engines carried keeps its value exactly, and one
    they each stamped land within a couple of seconds of each other."""
    o = ADDED_RE.findall(oracle["file"])
    s = ADDED_RE.findall(shell["file"])
    assert len(o) == len(s), (o, s)
    for a, b in zip(o, s):
        assert abs(float(a) - float(b)) < 5, (a, b)


class BellSpy(ThreadingHTTPServer):
    """Answers the wall's /api/authorize and records every bell the shell rings:
    the path, the JSON body, and cloud.json AS IT LOOKS at that moment — the
    only way to see whether a teardown landed before or after the write."""

    allow_reuse_address = True

    def __init__(self, cloud_file: Path):
        self.cloud_file = cloud_file
        self.hits = []
        self.skips = 0
        super().__init__(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.serve_forever,
                                       kwargs={"poll_interval": 0.02},
                                       daemon=True)
        self.thread.start()

    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = None
                try:
                    body = json.loads(raw.decode("utf-8"))
                except Exception:
                    pass
                if self.path == "/api/authorize":
                    # the wall's own probe, not a bell: n1's backend ignores it
                    srv.skips += 1
                else:
                    snap = (srv.cloud_file.read_text(encoding="utf-8")
                            if srv.cloud_file.exists() else None)
                    srv.hits.append((self.path, body, snap))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"success": true}')

            do_GET = do_POST

            def log_message(self, *a):
                pass

        return H

    def port(self) -> int:
        return self.server_address[1]

    @property
    def origin(self) -> str:
        return "http://127.0.0.1:%d" % self.server_address[1]


class Pair:
    """The Flask oracle and one shell process, sharing a seeded cloud.json per
    case. The oracle's bells are in-process functions in app.py; the shell rings
    them over loopback, so both are recorded in the same tuple shape."""

    def __init__(self, tmp_path: Path, monkeypatch, provider: Provider | None):
        self.provider = provider
        self.home = tmp_path / "shell-home"
        self.cfg = self.home / "config"
        self.cfg.mkdir(parents=True, exist_ok=True)
        self.shell_file = self.cfg / "cloud.json"
        self.oracle_file = tmp_path / "oracle-config" / "cloud.json"

        monkeypatch.setenv("HOME", str(tmp_path / "oracle-home"))
        # A proxy in the environment would rewrite the stub dial for one engine
        # and not the other; keep 127.0.0.1 direct for both.
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
        # The router table's inputs are import-time constants in app.py.
        _STORE_PATHS[:] = [str(self.oracle_file), str(self.oracle_file.parent),
                           str(self.shell_file), str(self.cfg)]
        monkeypatch.setattr(appmod, "CLOUD_FILE", self.oracle_file)
        monkeypatch.setattr(appmod, "CONFIG_DIR", self.oracle_file.parent)
        monkeypatch.setattr(appmod, "log_issue", lambda *a, **k: None)
        self.bells = []
        monkeypatch.setattr(
            appmod, "_litellm_routes_may_have_changed",
            lambda reason: self._bell("routes-changed", reason))
        monkeypatch.setattr(
            appmod, "_stop_harness",
            lambda key: self._bell("stop-harness", key))
        self.client = appmod.app.test_client()

        self.spy = BellSpy(self.shell_file)
        self.shell = Shell(self.home, self.spy.origin, owner_flag=False)

    def _bell(self, kind, arg):
        snap = (self.oracle_file.read_text(encoding="utf-8")
                if self.oracle_file.exists() else None)
        self.bells.append((kind, arg, snap))

    def seed(self, text: str | None, mode=0o600):
        for path in (self.oracle_file, self.shell_file):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.parent.chmod(0o755)
            if text is None:
                path.unlink(missing_ok=True)
                continue
            path.write_text(text, encoding="utf-8")
            path.chmod(mode)

    def close(self):
        self.shell.stop()
        self.spy.shutdown()
        self.spy.thread.join(timeout=5)
        self.spy.server_close()

    def case(self, route, payload, seed=SEED_ONE, headers=None):
        """Same seed, then fire."""
        self.seed(seed)
        return self.fire(route, payload, headers)

    def fire(self, route, payload, headers=None):
        """Same request bytes at both engines, oracle first. Returns the
        response pair, both files, and the bells each side produced — used
        directly by the tests that freeze the store between seed and call."""
        raw = (json.dumps(payload).encode("utf-8")
               if isinstance(payload, (dict, list)) else payload)
        self.bells = []
        self.spy.hits = []
        if self.provider is not None:
            self.provider.seen = []

        r = self.client.post(route, data=raw,
                             content_type="application/json",
                             headers=headers or {})
        oracle = {"status": r.status_code, "body": r.data,
                  "ctype": r.headers.get("Content-Type", ""),
                  "file": self.oracle_file.read_text(encoding="utf-8")
                  if self.oracle_file.exists() else None,
                  "mode": stat.S_IMODE(self.oracle_file.stat().st_mode)
                  if self.oracle_file.exists() else None}
        o_bells = [(k, mask(a), mask(s)) for k, a, s in self.bells]

        # n1's Shell.post already normalizes to status/body/ctype
        s = self.shell.post(route, raw)
        shell = {"status": s["status"], "body": s["body"], "ctype": s["ctype"],
                 "file": self.shell_file.read_text(encoding="utf-8")
                 if self.shell_file.exists() else None,
                 "mode": stat.S_IMODE(self.shell_file.stat().st_mode)
                 if self.shell_file.exists() else None}
        # The shell rings its bells over loopback; a bell it rings BEFORE the
        # write (stop-harness) has to arrive BEFORE the write's response, so by
        # now the spy has them all. Anything that is not one of the two bells
        # means the shell leaned on the relay.
        s_bells = []
        for path, body, snap in self.spy.hits:
            if path == "/api/gateway/routes-changed":
                s_bells.append(("routes-changed",
                                mask((body or {}).get("reason")), mask(snap)))
            elif path.startswith("/api/service/") and path.endswith("/stop-harness"):
                s_bells.append(("stop-harness", mask(
                    path[len("/api/service/"):-len("/stop-harness")]),
                    mask(snap)))
            else:
                s_bells.append(("UNEXPECTED", path, None))
        seen = self.provider.seen if self.provider is not None else None
        return {"oracle": oracle, "shell": shell, "bells": (o_bells, s_bells),
                "provider": seen, "raw": raw}


def compare(res, *, added=True):
    """One answer from both engines: status, bytes, content type, file, mode,
    bells and (when the case dialed it) what the upstream was sent."""
    o, s = res["oracle"], res["shell"]
    assert o["status"] == s["status"], res["raw"]
    ob, sb = mask(o["body"]), mask(s["body"])
    assert ob == sb, (o["body"], s["body"])
    assert o["ctype"].split(";")[0] == s["ctype"].split(";")[0]
    assert "application/json" in o["ctype"]
    assert mask(o["file"]) == mask(s["file"]), (o["file"], s["file"])
    assert o["mode"] == s["mode"], (oct(o["mode"] or 0), oct(s["mode"] or 0))
    if o["file"] is not None and o["status"] == 200:
        assert o["mode"] == 0o600
    assert res["bells"][0] == res["bells"][1], res["bells"]
    if added:
        assert_added_shape(o, s)
    if res["provider"] is not None:
        # each engine dials the stub at most once: the log is either empty (the
        # answer came from a 400/404 before the wire) or the SAME request twice,
        # one per engine. What they sent is pinned per case below.
        assert len(res["provider"]) in (0, 2), res["provider"]
        if len(res["provider"]) == 2:
            assert res["provider"][0] == res["provider"][1], res["provider"]
    return o, s


def payload_at(res):
    """The JSON body one engine sent upstream, with its top-level key order."""
    hit = res["provider"][0]
    return hit["path"], hit["auth"], hit["payload"], list(hit["payload"].keys())


# ── add ─────────────────────────────────────────────────────────────────────

ADD_CASES = [
    ("minimal", SEED_ONE, {"name": "Tiny", "base_url": "http://tiny.example"}),
    ("empty-store", None, {"name": "First", "base_url": "https://a.example/v1"}),
    # the preset fills base_url AND the label-name; the model loses models/
    ("preset-google", SEED_ONE,
     {"provider": "google", "api_key": "***",
      "model": "models/gemini-3-flash"}),
    # provider is stripped and lowered, and an empty name takes the label
    ("preset-space-name", SEED_ONE,
     {"provider": " OpenAI ", "name": "", "base_url": ""}),
    ("preset-groq", SEED_ONE, {"provider": "groq", "name": "G"}),
    # unknown provider, so the provider comes from the raw base's host
    ("host-lookup", SEED_ONE, {"name": "X", "base_url": "https://api.x.ai/v1"}),
    ("host-openai", SEED_ONE,
     {"name": "Mirror", "base_url": "https://API.OpenAI.com/v1/"}),
    # norm adds /v1 and drops a trailing slash; the stored base_url is normed
    ("norm-path", SEED_ONE,
     {"name": "Beta", "base_url": " https://beta.example/api/v1beta/x "}),
    ("norm-v1-suffix", SEED_ONE,
     {"name": "Gamma", "base_url": "https://gamma.example/v1/anything"}),
    ("norm-none", SEED_ONE,
     {"name": "Delta", "base_url": "https://delta.example/api/openai"}),
    # 60 CHARACTERS, and the file has to hold them as \uXXXX like Python does
    ("unicode-name", SEED_ONE,
     {"name": "É" * 80, "base_url": "https://u.example/v1"}),
    # models/ survives the 120-char cut and is only then removed
    ("model-cut", SEED_ONE,
     {"name": "M", "base_url": "https://m.example/v1",
      "model": "models/" + "z" * 130}),
    ("model-unicode", SEED_ONE,
     {"name": "M", "base_url": "https://m.example/v1", "model": "ő" * 130}),
    ("key-long", SEED_ONE,
     {"name": "K", "base_url": "https://k.example/v1", "api_key": "***" * 500}),
    # a posted 0 is falsy, so the name is '' and the request is rejected
    ("fields-falsy", SEED_ONE, {"name": 0, "base_url": False}),
    ("number-name", SEED_ONE, {"name": 42, "base_url": "https://n.example"}),
    # no preset for '' and base_url stays '' -> name required
    ("no-name", SEED_ONE, {"base_url": "https://x.example/v1"}),
    ("name-only", SEED_ONE, {"name": "NoBase"}),
    # upper-case scheme: the regex is case-sensitive
    ("bad-scheme", SEED_ONE, {"name": "A", "base_url": "HTTP://x.example"}),
    ("slash-only", SEED_ONE, {"name": "A", "base_url": "https://"}),
    ("space-after", SEED_ONE, {"name": "A", "base_url": "https:// x.example"}),
    ("not-json", SEED_ONE, b'{"name": "A",}'),
    ("array-body", SEED_ONE, [1, 2]),
    ("body-null", SEED_ONE, None),
    ("weird-key-order", SEED_ONE,
     {"base_url": "https://w.example/v1", "name": "W", "provider": "groq"}),
]


@pytest.mark.parametrize("label,seed,payload", ADD_CASES,
                         ids=[c[0] for c in ADD_CASES])
def test_add_answers_both_engines(tmp_path, monkeypatch, label, seed, payload):
    """The record shape, the ceiling, the validation strings and the
    routes-changed bell (after the save) come out of the shell, byte for byte."""
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        res = pair.case("/api/cloud/add", payload, seed=seed)
        o, s = compare(res)
        posted = payload if isinstance(payload, dict) else {}
        if o["status"] == 200:
            body = json.loads(o["body"])
            assert re.fullmatch(r"c[0-9a-f]{8}", body["id"]), body
            pub = body["endpoint"]
            assert sorted(pub) == ["base_url", "chat_harness", "has_key", "id",
                                   "key_hint", "model", "name", "provider"], pub
            assert pub["id"] == body["id"]
            assert pub["has_key"] == bool(posted.get("api_key"))
            # _cloud_public: `…<last 4>` for a key over 4 chars, `set` for a
            # short one, '' for none — and never the key itself.
            key = str(posted.get("api_key") or "")
            want_hint = ("…" + key[-4:]) if len(key) > 4 else ("set" if key else "")
            assert pub["key_hint"] == want_hint, pub
            assert "api_key" not in json.dumps(body), body
            assert pub["chat_harness"] == "hermes", pub
            # one bell, after the save, carrying app.py's own reason text
            assert res["bells"][0] == [
                ("routes-changed", "cloud endpoint added: @@ID@@",
                 mask(s["file"]))], res["bells"]
        else:
            assert res["bells"][0] == [], res["bells"]
    finally:
        pair.close()


def test_add_at_the_ceiling(tmp_path, monkeypatch):
    """12 is the app's whole point, and the count in the message is the count
    of PARSED records — the broken ones do not count."""
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        res = pair.case("/api/cloud/add", {"name": "One too many",
                                           "base_url": "https://x.example/v1"},
                        seed=ceiling(12))
        o, s = compare(res)
        assert o["status"] == 400
        assert json.loads(o["body"]) == {
            "success": False, "message": "cloud endpoint limit reached (12)"}
        assert o["file"] == ceiling(12)          # untouched
        assert res["bells"][0] == []
        # 11 + one broken record: the broken one is invisible, so this fits
        seed11 = cloud_text({f"c-{i}": dict(EP, name=f"E{i}") for i in range(11)}
                            )[:-1] + ',\n "junk": 5\n}\n'
        res2 = pair.case("/api/cloud/add", {"name": "Fits",
                                            "base_url": "https://y.example/v1"},
                         seed=seed11)
        o2, s2 = compare(res2)
        assert o2["status"] == 200
        assert '"junk"' not in o2["file"], o2["file"]
    finally:
        pair.close()


# ── remove ──────────────────────────────────────────────────────────────────

def test_remove_rings_the_bell_after_the_save(tmp_path, monkeypatch):
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        res = pair.case("/api/cloud/remove", {"id": "c-one"}, seed=SEED_TWO)
        o, s = compare(res)
        assert o["status"] == 200
        assert json.loads(o["body"]) == {"success": True}
        assert json.loads(o["file"]) == {"c-two": EP_HARNESS}
        # the surviving record keeps its key order, and the file is still
        # indent=2 with the trailing newline
        assert o["file"] == cloud_text({"c-two": EP_HARNESS})
        bell_name, bell_reason, snap = res["bells"][0][0]
        assert (bell_name, bell_reason) == (
            "routes-changed", "cloud endpoint removed: c-one")
        assert snap == mask(o["file"]), "the bell has to follow the save"
    finally:
        pair.close()


def test_remove_missing_id_answers_404(tmp_path, monkeypatch):
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        for payload in ({"id": "nope"}, {"id": 5}, {"nothing": 1}, None, b"{"):
            res = pair.case("/api/cloud/remove", payload, seed=SEED_ONE)
            o, s = compare(res)
            assert o["status"] == 404, payload
            assert json.loads(o["body"]) == {"success": False,
                                             "message": "endpoint not found"}
            assert o["file"] == SEED_ONE
            assert res["bells"][0] == []
    finally:
        pair.close()


def test_remove_tears_down_a_paired_hermes_profile(tmp_path, monkeypatch):
    """`hermes profile delete <name> -y` with stdin closed, its result ignored.
    A PATH stub proves the shell ran it with the same argv; the profile name
    exists nowhere, so the failure has to stay invisible."""
    stub = tmp_path / "bin"
    stub.mkdir()
    log = tmp_path / "hermes.argv"
    (stub / "hermes").write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$@\" >> \"$HERMES_STUB_LOG\"\nexit 3\n",
        encoding="utf-8")
    (stub / "hermes").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HERMES_STUB_LOG", str(log))

    pair = Pair(tmp_path, monkeypatch, None)
    try:
        res = pair.case("/api/cloud/remove", {"id": "c-two"}, seed=SEED_TWO)
        compare(res)
        assert res["oracle"]["status"] == 200 and res["shell"]["status"] == 200
        assert json.loads(res["oracle"]["file"]) == {"c-one": EP}
        lines = log.read_text(encoding="utf-8").split("\n")
        # one call per engine, same argv
        assert lines[:2] == ["profile", "delete"]
        assert lines[2] == "parity-not-a-real-profile"
        assert lines[3] == "-y"
        assert lines.count("-y") == 2
    finally:
        pair.close()


def test_remove_an_unwritable_store(tmp_path, monkeypatch):
    """The write fails, so 500 with the errno and the REAL cloud.json path —
    the shell writes through a temp file but must not leak its name."""
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        pair.seed(SEED_ONE)
        # Both engines now write this store in place, so an unwritable FILE is
        # the condition they share: same errno, same path in the message (the
        # shell must not report a temp-file name).
        for path in (pair.oracle_file, pair.shell_file):
            path.chmod(0o444)
        res = pair.fire("/api/cloud/remove", {"id": "c-one"})
        o, s = compare(res)
        assert o["status"] == 500
        assert json.loads(o["body"])["success"] is False
        assert "Permission denied" in o["body"].decode(), o["body"]
        assert "cloud.json" in o["body"].decode("utf-8", "replace")
        assert res["bells"][0] == []
    finally:
        for path in (pair.oracle_file, pair.shell_file):
            path.chmod(0o600)
        pair.close()


# ── set ─────────────────────────────────────────────────────────────────────

SET_CASES = [
    ("model", {"id": "c-one", "model": "gpt-new"}),
    ("model-prefix", {"id": "c-one", "model": "models/gemini-x"}),
    ("model-null-keeps", {"id": "c-one", "model": None}),
    ("model-empty-clears", {"id": "c-one", "model": ""}),
    ("model-number", {"id": "c-one", "model": 7}),
    ("model-cut", {"id": "c-one", "model": "models/" + "q" * 130}),
    ("only-model-noop", {"id": "c-one", "model": "gpt-x"}),
    ("harness-localai", {"id": "c-one", "harness": "localai"}),
    ("harness-litellm", {"id": "c-two", "harness": "litellm"}),
    # 'gateway' is a router word, not a CHAT_HARNESS_KINDS entry
    ("harness-gateway", {"id": "c-one", "harness": "gateway"}),
    # 'hermes' is the default: the chat_harness key goes away entirely
    ("harness-hermes-default", {"id": "c-two", "harness": "hermes"}),
    ("harness-falsy", {"id": "c-two", "harness": 0}),
    ("harness-empty", {"id": "c-two", "harness": ""}),
    ("harness-bogus", {"id": "c-one", "harness": "bogus"}),
    ("harness-upper", {"id": "c-one", "harness": "LocalAI"}),
    ("no-harness-no-bell", {"id": "c-one", "model": "gpt-y"}),
    ("missing-id", {"id": "zzz", "model": "x"}),
    ("missing-fields", {"id": "c-one"}),
    ("bad-body", b'{"id": "c-one",}'),
]


@pytest.mark.parametrize("label,payload", SET_CASES,
                         ids=[c[0] for c in SET_CASES])
def test_set_answers_both_engines(tmp_path, monkeypatch, label, payload):
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        res = pair.case("/api/cloud/set", payload, seed=SEED_TWO)
        o, s = compare(res)
        assert o["status"] in (200, 400, 404)
        harness = payload.get("harness") if isinstance(payload, dict) else None
        eid = payload.get("id") if isinstance(payload, dict) else None
        kinds = ("opencode", "openclaw", "openhands", "localai", "litellm")
        if harness in kinds:
            assert json.loads(o["file"])[eid]["chat_harness"] == harness
        elif harness in ("hermes", 0, ""):
            assert "chat_harness" not in json.loads(o["file"])[eid]
        elif harness is not None:
            assert json.loads(o["body"])["message"].startswith(
                "Unknown harness:")
            assert o["file"] == SEED_TWO
    finally:
        pair.close()


def test_set_harness_stops_the_harness_before_the_write(tmp_path, monkeypatch):
    """The ordering is the whole reason the harness stops: the router has to go
    down before its upstream disappears. The bell snapshots cloud.json on
    arrival, so a teardown that arrives after the write fails here."""
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        res = pair.case("/api/cloud/set", {"id": "c-two", "harness": "litellm"},
                        seed=SEED_TWO)
        o, s = compare(res)
        assert o["status"] == 200
        bells = res["bells"][0]
        assert [b[0] for b in bells] == ["stop-harness"], bells
        assert bells[0][1] == "cloud-c-two"
        # at bell time the stored harness was still the OLD one
        assert '"chat_harness": "localai"' in mask(bells[0][2])
        assert bells[0][2] == mask(SEED_TWO)
        # and the write landed after it
        assert res["bells"][1] == [("stop-harness", "cloud-c-two", mask(SEED_TWO))]
        assert o["file"] != SEED_TWO
    finally:
        pair.close()


def test_set_populates_the_probe_cache(tmp_path, monkeypatch):
    """`_CLOUD_PROBE_CACHE` is this process's dict, read by the probe GET (which
    stays relayed), so the only thing these writes owe it is the invalidation:
    remove and set pop the eid, add never does (a new id has no entry), and set
    fills nothing. Pinned against app.py's source, next to the answer check."""
    src = Path(appmod.__file__).read_text(encoding="utf-8")
    cloud = src.split("@app.route('/api/cloud/add'")[1].split(
        "@app.route('/api/cloud/probe")[0]
    for route in ("cloud_remove", "cloud_set"):
        body = cloud.split(f"def {route}():")[1].split("@app.route")[0]
        assert "_CLOUD_PROBE_CACHE.pop(eid, None)" in body, route
    assert "_CLOUD_PROBE_CACHE" not in cloud.split("def cloud_add():")[1].split(
        "@app.route")[0], "add must not touch the probe cache"
    assert "_CLOUD_PROBE_CACHE[" not in cloud, "no write route fills the cache"
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        res = pair.case("/api/cloud/set", {"id": "c-one", "model": "gpt-new"},
                        seed=SEED_ONE)
        compare(res)
        assert json.loads(res["oracle"]["file"])["c-one"]["model"] == "gpt-new"
        assert res["bells"][0] == [], "a model edit must not ring any bell"
    finally:
        pair.close()


# ── chat ────────────────────────────────────────────────────────────────────

GOOD_ANSWER = {"choices": [{"message": {"role": "assistant",
                                        "content": "The answer"},
                            "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 3, "completion_tokens": 2,
                         "total_tokens": 5},
               "model": "gpt-upstream"}


def chat_case(provider: Provider, **over):
    ep = ep_at(provider.base(), **over)
    return cloud_text({"c-one": ep})


# (label, endpoint/request overrides, provider answer, status, message, content)
CHAT_CASES = [
    ("happy", {}, GOOD_ANSWER, 200, None, "The answer"),
    # an absent content falls back to the choice's `text`
    ("text-fallback", {}, {"choices": [{"text": "From text"}]}, 200, None,
     "From text"),
    # `if content is None` — an empty content is NOT replaced by text
    ("empty-content", {"messages": [{"role": "user", "content": ""}]},
     {"choices": [{"message": {"content": ""}, "text": "ignored"}]}, 200, None,
     ""),
    ("content-none-text", {"messages": [{"role": "user", "content": None}]},
     {"choices": [{"message": {"content": None}, "text": "T"}]}, 200, None, "T"),
    # a message with no message object at all: `(or [{}])` gives {}
    ("no-message", {}, {"choices": [{}]}, 200, None, ""),
    # `choices` shapes that raise inside app.py's own try
    ("choices-empty", {}, {"choices": []}, 200, None, ""),
    ("choices-null", {}, {"choices": None}, 200, None, ""),
    ("choices-str", {}, {"choices": "abc"}, 502,
     "'str' object has no attribute 'get'", None),
    ("choices-list-of-str", {}, {"choices": ["x"]}, 502,
     "'str' object has no attribute 'get'", None),
    # a dict is subscripted with 0 -> KeyError, whose str() is just "0"
    ("choices-dict", {}, {"choices": {"a": 1}}, 502, "0", None),
    ("choices-number", {}, {"choices": 5}, 502,
     "'int' object is not subscriptable", None),
    # falsy choices are replaced by [{}], so 0 and "" answer 200, not 502
    ("choices-zero", {}, {"choices": 0}, 200, None, ""),
    ("choices-empty-str", {}, {"choices": ""}, 200, None, ""),
    ("choices-true", {}, {"choices": True}, 502,
     "'bool' object is not subscriptable", None),
    ("root-array", {}, [1, 2], 502, "'list' object has no attribute 'get'", None),
    ("root-string", {}, "hi", 502, "'str' object has no attribute 'get'", None),
    ("root-null", {}, None, 502, "'NoneType' object has no attribute 'get'", None),
    # a truthy non-dict `message` raises on .get('content')
    ("message-str", {}, {"choices": [{"message": "hi"}]}, 502,
     "'str' object has no attribute 'get'", None),
    ("message-number", {}, {"choices": [{"message": 3}]}, 502,
     "'int' object has no attribute 'get'", None),
    # an HTTPError body is read as text and interpolated raw: what the stub sent
    # was JSON, so the quotes are part of the message
    ("provider-500", {}, (500, "boom"), 502,
     'provider returned HTTP 500: "boom"', None),
    # `e.read().decode(...)[:300]` — the cut happens after the quotes
    ("provider-400-body", {}, (400, "bad " * 200), 502,
     'provider returned HTTP 400: ' + ('"' + "bad " * 200 + '"')[:300], None),
    # a 200 whose body is not JSON is a decode error, not a crash
    ("provider-html", {}, (200, b"<html>not json</html>"), 502,
     "Expecting value: line 1 column 1 (char 0)", None),
    ("provider-empty", {}, (200, b""), 502,
     "Expecting value: line 1 column 1 (char 0)", None),
    # max_tokens: `if mt:` then int(mt), clamped into 1..=8192
    ("max-tokens-big", {"max_tokens": 12000}, GOOD_ANSWER, 200, None, None),
    ("max-tokens-string", {"max_tokens": "512"}, GOOD_ANSWER, 200, None, None),
    ("max-tokens-junk", {"max_tokens": "nano"}, GOOD_ANSWER, 200, None, None),
    ("max-tokens-zero", {"max_tokens": 0}, GOOD_ANSWER, 200, None, None),
    ("max-tokens-float", {"max_tokens": 512.7}, GOOD_ANSWER, 200, None, None),
    ("max-tokens-neg", {"max_tokens": -5}, GOOD_ANSWER, 200, None, None),
    ("max-tokens-true", {"max_tokens": True}, GOOD_ANSWER, 200, None, None),
    ("max-tokens-list", {"max_tokens": [5]}, GOOD_ANSWER, 200, None, None),
    ("no-key", {"api_key": ""}, GOOD_ANSWER, 200, None, None),
    ("model-from-endpoint", {}, GOOD_ANSWER, 200, None, None),
    # the request's own model beats the endpoint's
    ("req-model", {"req_model": "override-model"}, GOOD_ANSWER, 200, None, None),
    ("endpoint-model-null", {"model": None}, GOOD_ANSWER, 400,
     "no model chosen — pick one (the endpoint advertises none if "
     "the probe failed)", None),
    ("endpoint-model-empty", {"model": ""}, GOOD_ANSWER, 400,
     "no model chosen — pick one (the endpoint advertises none if "
     "the probe failed)", None),
    ("no-messages", {"messages": []}, GOOD_ANSWER, 400, "messages required",
     None),
    ("messages-string", {"messages": "hello"}, GOOD_ANSWER, 400,
     "messages required", None),
    ("messages-dict", {"messages": {"role": "user"}}, GOOD_ANSWER, 400,
     "messages required", None),
    # non-dict messages are dropped, which can empty the list entirely
    ("non-dict-message", {"messages": ["hello"]}, GOOD_ANSWER, 200, None,
     "The answer"),
    ("role-number", {"messages": [{"role": 7, "content": "x"}]}, GOOD_ANSWER,
     200, None, None),
    ("unicode-content", {"messages": [{"role": "user", "content": "héllo ✓"}]},
     GOOD_ANSWER, 200, None, None),
]


@pytest.mark.parametrize("label,over,answer,want,message,content", CHAT_CASES,
                         ids=[c[0] for c in CHAT_CASES])
def test_chat_proxies_to_the_same_upstream(tmp_path, monkeypatch, label, over,
                                           answer, want, message, content):
    """Both engines dial the same stub: same URL, same headers, same payload.
    Whatever the upstream answers, the reply is the same bytes — including the
    502 messages, which are a KeyError, an AttributeError, a TypeError or
    urllib's own words."""
    provider = Provider()
    try:
        status, body = answer if isinstance(answer, tuple) else (200, answer)
        provider.script(status, body)
        pair = Pair(tmp_path, monkeypatch, provider)
        try:
            payload = {"id": "c-one", "messages": over.get(
                "messages", [{"role": "user", "content": "hi"}])}
            if "max_tokens" in over:
                payload["max_tokens"] = over["max_tokens"]
            if "req_model" in over:
                payload["model"] = over["req_model"]
            res = pair.case("/api/cloud/chat", payload,
                            seed=chat_case(provider, **over))
            o, s = compare(res, added=False)
            assert o["status"] == want, (o["status"], o["body"], s["body"])
            assert res["bells"][0] == [], "chat must not ring any bell"
            got = json.loads(o["body"])
            if message is not None:
                assert got["message"] == message, (label, got)
            if content is not None:
                assert got["content"] == content, (label, got)
            if res["provider"]:
                path, auth, sent, keys = payload_at(res)
                # app.py dials base_url + '/chat/completions' verbatim
                assert path == "/v1/chat/completions", path
                if over.get("api_key", EP["api_key"]):
                    assert auth == "Bearer " + EP["api_key"], auth
                else:
                    # `if ep.get('api_key')` — an empty key sends no header at all
                    assert auth == "", auth
                # the key order the OpenAI endpoint is handed
                want_keys = ["model", "messages"]
                mt = over.get("max_tokens")
                if mt and _py_int(mt) is not None:
                    want_keys.append("max_tokens")
                assert keys == want_keys, keys
                if mt:
                    n = _py_int(mt)
                    if n is not None:
                        assert sent["max_tokens"] == max(1, min(8192, n)), sent
                    else:
                        assert "max_tokens" not in sent, sent
            else:
                # a 400 or 404 never reaches the wire
                assert want in (400, 404), (label, o["body"])
        finally:
            pair.close()
    finally:
        provider.stop()


def _py_int(v):
    """int(x) as app.py's `int(mt)` would: None when it would raise."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    if isinstance(v, str):
        try:
            return int(v.strip())
        except ValueError:
            try:
                return int(float(v.strip()))
            except ValueError:
                return None
    return None


def test_chat_trims_the_transcript_at_the_wire(tmp_path, monkeypatch):
    """The last 32 messages, role[:16], content[:16000] — the provider sees the
    trimmed form, so a drift in any of the three shows up here."""
    provider = Provider()
    provider.script(200, GOOD_ANSWER)
    try:
        msgs = ([{"role": "user", "content": f"m{i} " + "x" * 100}
                 for i in range(40)]
                + [{"role": "system", "content": "y" * 20000}]
                + [{"role": "a" * 30, "content": "last"}])
        pair = Pair(tmp_path, monkeypatch, provider)
        try:
            res = pair.case("/api/cloud/chat", {"id": "c-one", "messages": msgs},
                            seed=chat_case(provider))
            compare(res, added=False)
            _, _, payload, _ = payload_at(res)
            sent = payload["messages"]
            assert len(sent) == 32, len(sent)
            assert sent[0]["content"].startswith("m10 "), sent[0]
            assert sent[-1]["role"] == "a" * 16, sent[-1]
            big = [m for m in sent if len(m["content"]) > 1000]
            assert len(big) == 1 and len(big[0]["content"]) == 16000, big
            assert all(m["role"] == "user" for m in sent[:20]), sent[:3]
        finally:
            pair.close()
    finally:
        provider.stop()


def test_chat_dials_the_stored_url_verbatim(tmp_path, monkeypatch):
    """`urllib.request.Request((ep.get('base_url') or '') + '/chat/completions')`
    — no re-normalizing at dial time, so a base that was hand-edited into the
    store with a trailing slash produces the doubled slash on BOTH engines. The
    tidying happens once, in `_cloud_norm_base` at add time."""
    provider = Provider()
    provider.script(200, GOOD_ANSWER)
    pair = Pair(tmp_path, monkeypatch, provider)
    try:
        for base in (provider.base() + "/", provider.base() + "//",
                     f"http://127.0.0.1:{provider.port()}",
                     f"http://127.0.0.1:{provider.port()}/v1/openai"):
            res = pair.case("/api/cloud/chat",
                            {"id": "c-one",
                             "messages": [{"role": "user", "content": "hi"}]},
                            seed=cloud_text({"c-one": ep_at(base)}))
            o, s = compare(res, added=False)
            assert o["status"] == 200, (base, o["body"])
            path = payload_at(res)[0]
            # the stub logs the request target, which is the URL's path
            assert path == urlsplit(base).path + "/chat/completions", (
                base, path)
    finally:
        pair.close()
        provider.stop()


def test_chat_answers_for_a_closed_port(tmp_path, monkeypatch):
    """urllib's message is a URLError string; the shell has to print the same
    one instead of reqwest's wording."""
    provider = Provider()
    port = provider.closed_port()
    pair = Pair(tmp_path, monkeypatch, None)
    try:
        seed = cloud_text({"c-one": ep_at(f"http://127.0.0.1:{port}/v1")})
        res = pair.case("/api/cloud/chat",
                        {"id": "c-one",
                         "messages": [{"role": "user", "content": "hi"}]},
                        seed=seed)
        o, s = compare(res, added=False)
        assert o["status"] == 502
        assert "Connection refused" in o["body"].decode()
        assert json.loads(o["body"])["message"] == (
            "<urlopen error [Errno 111] Connection refused>"), o["body"]
    finally:
        pair.close()


def test_chat_404_and_the_no_model_400(tmp_path, monkeypatch):
    provider = Provider()
    provider.script(200, GOOD_ANSWER)
    try:
        pair = Pair(tmp_path, monkeypatch, provider)
        try:
            res = pair.case("/api/cloud/chat",
                            {"id": "nope",
                             "messages": [{"role": "user", "content": "hi"}]},
                            seed=chat_case(provider))
            o, s = compare(res, added=False)
            assert o["status"] == 404
            assert json.loads(o["body"]) == {"success": False,
                                             "message": "endpoint not found"}
            assert res["provider"] == []

            res2 = pair.case("/api/cloud/chat",
                             {"messages": [{"role": "user", "content": "hi"}]},
                             seed=chat_case(provider, model=None))
            o2, s2 = compare(res2, added=False)
            # no id at all is `str('' or '')` -> not in the store
            assert o2["status"] == 404, o2["body"]
            assert json.loads(o2["body"])["message"] == "endpoint not found"
            assert res2["provider"] == []
        finally:
            pair.close()
    finally:
        provider.stop()


# ── the routes are the shell's, unconditionally ─────────────────────────────

def test_no_owner_flag_still_answers_every_route(tmp_path, monkeypatch):
    """There is no MANAGER_CLOUD_OWNER: these four writes belong to the shell
    the moment it owns the wall, so nothing here may reach the Python."""
    provider = Provider()
    provider.script(200, GOOD_ANSWER)
    pair = Pair(tmp_path, monkeypatch, provider)
    try:
        for route, payload in (("/api/cloud/add",
                                {"name": "A", "base_url": "https://a.example"}),
                               ("/api/cloud/remove", {"id": "c-one"}),
                               ("/api/cloud/set", {"id": "c-one",
                                                   "model": "m"}),
                               ("/api/cloud/chat",
                                {"messages": [{"role": "user",
                                               "content": "hi"}]})):
            res = pair.case(route, payload, seed=chat_case(provider))
            compare(res)
            assert res["shell"]["body"] != b""
            for path, _body, _snap in pair.spy.hits:
                assert path in ("/api/gateway/routes-changed",
                                "/api/service/cloud-c-one/stop-harness"), path
    finally:
        pair.close()
        provider.stop()
