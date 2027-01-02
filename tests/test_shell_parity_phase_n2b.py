"""N.2b parity: the friend rail answered by the Rust shell.

  POST /api/model-access/friend            app.py l.7846
  GET  /api/model-access/friend/script     app.py l.7942
  GET  /api/fs/<slug>/<token>.<ext>        app.py l.7959

This is the family that hands a stranger an agent setup script, so the byte
shape of the answer IS the product:

* The script has ONE generator. `friend_scripts.rs` is generated from app.py's
  two templates (bash + PowerShell) by tools/gen_friend_scripts.py, and the
  placeholder substitution runs in the dict's insertion order. In PowerShell
  mode every value is quoted and an apostrophe inside it doubles — including
  the name inside the header COMMENT, which is where a port usually forgets.
* The router table (`_litellm_router_config`) is live state: cloud endpoints
  from cloud.json plus every card whose port is LISTENING right now, each
  probed with GET /v1/models. It decides three things the user sees: the
  allowlist sent to the gateway (`_model_name_siblings`), the name baked into
  the script (`_friend_default_model_name`), and the comment line under it
  (`_model_legend_for`). A card that answers /v1/models is named by what it
  ANSWERS, not by what services.json hoped for.
* Two names per card, and the alias never shadows: `svc-<key>` plus the slugged
  readable name. Siblings returns the readable one FIRST; the default name
  prefers a non-internal service route, then any service, then any route, then
  the literal MODEL-NAME.
* `_friends_save` is `json.dumps(rows, indent=1)` (ensure_ascii default) into
  ~/.local/share/llm-manager/friends.json at 0600, and the row's key ORDER is
  part of the bytes.
* A row that predates the download link gets a `dl` token during a GET
  (`_friend_with_dl`) — a GET that writes the store, and the token then appears
  in the same response's `dl_urls`.
* `/api/fs/<slug>/<token>.<ext>` is a bearer-URL route: app.py's gate returns
  after the cross-site and rebinding walls and BEFORE the Manager token check,
  so the token in the path is the whole credential. The extension picks the
  platform (ps1 / sh / bash); an unknown extension must be indistinguishable
  from a wrong token.

Modes: like N.1/N.2a. Stub mode when :4000 is free — run this file inside a
private network namespace to get it on a box that runs a real gateway:
  unshare -rn bash -c 'ip link set lo up; exec pytest tests/test_shell_parity_phase_n2b.py'
Live mode otherwise: both engines authenticate to the real gateway with one fake
master key pinned in their sandboxed HOMEs, so the mint is refused and the
refusal bytes are what gets compared.

The card half of the router table needs a port that IS listening, so these tests
run their own /v1/models stub and name that port in a fixture services.json —
both engines dial the same stub, which is what makes `served as <id>` and the
`openai/<id>` params comparable instead of environment-dependent.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_n2b.py
"""
import json
import os
import re
import stat
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO := os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

requests = pytest.importorskip("requests")

from test_shell_parity_phase_n1 import (  # noqa: E402
    FAKE_MGR_KEY,
    MA_PORT,
    BellBackend,
    Shell,
    appmod,
    gw,
)
from test_shell_parity_phase_j1 import make_stub  # noqa: E402

FRIEND_ROUTE = "/api/model-access/friend"
SCRIPT_ROUTE = "/api/model-access/friend/script"
FRIENDS_REL = ".local/share/llm-manager/friends.json"

BOX = "box.example.ts.net"

# Built at runtime so no secret-shaped literal lands in this file whole.
GW_KEY = "sk" + "-friendstub-" + "plain1"
GW_HASH = "ha" + "sh-friend-1"
SEED_KEY = "sk" + "-seed-" + "notreal1"
SEED_SECRET = "fk-" + "seedsecretseedsecretseed1"
SEED_DL = "qrtwxyz234"

GW_OK = [(200, json.dumps({
    "key": GW_KEY,
    "key_info": {"token": GW_HASH, "models": ["svc-big"], "key_alias": "friend-ana-ruiz"},
}).encode())]

# One bare-route row (front 443 -> model backend :4000), the dashboard's own
# route on 3100, and the memory proxy's route on 19443 -> container 1935. That
# covers every _serve_url shape the script reads: a host with no port (so the
# fallback-port rule fires), a host that already carries one (so it must not),
# and a target that only matches by :port.
SERVE_TXT = f"""# tailscale serve configuration:

https://{BOX}
    proxies http://127.0.0.1:{MA_PORT}

https://{BOX}:3100
    proxies http://127.0.0.1:3100

https://{BOX}:19443
    proxies http://127.0.0.1:1935
"""


def py_friends_text(rows) -> str:
    """Exactly `_friends_save`: json.dumps(rows, indent=1), no trailing newline."""
    return json.dumps(rows, indent=1)


ROW_SEED = {
    "id": "fr-0ldrow00", "name": "Ana Ruiz", "viking_user": "ana-ruiz",
    "secret": SEED_SECRET, "litellm_key": SEED_KEY, "litellm_hash": "hash-seed",
    "models": ["svc-big"], "rpm": 7, "dl": SEED_DL,
    "created": "2027-01-01T00:00:00+00:00",
}
# The same row before the feature existed: no `dl`, so the GET has to mint one.
ROW_NO_DL = {k: v for k, v in ROW_SEED.items() if k != "dl"}


MASKS = [
    (re.compile(r'"id": "fr-[0-9a-f]{8}"'), '"id": "@@ID@@"'),
    # 'fk-' + token_urlsafe(24) = 35 chars; a fixed length here silently stops
    # matching the moment the generator changes, so the range stays loose.
    (re.compile(r'"secret": "[A-Za-z0-9_-]{20,}"'), '"secret": "@@SECRET@@"'),
    (re.compile(r'"dl": "[abcdefghjkmnpqrstuvwxyz23456789]{10}"'), '"dl": "@@DL@@"'),
    # friends.json is indented ('created': 'x') and the response body is compact
    # ('created':'x'), so the colon has to accept either spacing — a mask that
    # only fits one form silently stops hiding the clock.
    (re.compile(r'"created":\s*"[^"]*"'), '"created": "@@NOW@@"'),
    # inside the script / dl_urls the same tokens appear unquoted
    (re.compile(r"\bfr-[0-9a-f]{8}\b"), "@@ID@@"),
    (re.compile(r"\bfk-[A-Za-z0-9_-]{32}\b"), "@@SECRET@@"),
    (re.compile(r"\b[abcdefghjkmnpqrstuvwxyz23456789]{10}\b"), "@@DL@@"),
]


def mask(text):
    """Hide each engine's own random tokens, and its own clock. Everything else
    — key order, indentation, the whole script, the URL shapes — has to match."""
    if text is None:
        return None
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    for rx, repl in MASKS:
        text = rx.sub(repl, text)
    return text


class ServedCard(ThreadingHTTPServer):
    """Stand-in engine: answers GET /v1/models with the ids one running card
    would, so `served as <id>` is fixture data rather than host state."""

    allow_reuse_address = True

    def __init__(self, ids=None, status=200):
        self.payload = (json.dumps({"data": [{"id": i} for i in ids]})
                        if ids is not None else "{}").encode()
        self.status = status
        self.hits = []
        super().__init__(("127.0.0.1", 0), self._handler())

    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                srv.hits.append((self.command, self.path,
                                 self.headers.get("Authorization", "")))
                self.send_response(srv.status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(srv.payload)

            def log_message(self, *a):
                pass
        return H

    def origin(self) -> int:
        return self.server_address[1]


def card_services(port: int, card: str = "big") -> dict:
    """A services.json with one LIVE card (port = the ServedCard stub) and one
    dead-port card, so the alias/collision and skip rules both fire."""
    return {
        card: {
            "name": "Big Box", "loader": "llama.cpp",
            "model": "Qwen3.8-27B-Q4_K_M.gguf", "gateway_name": "big-card",
            "model_file": "/data/models/qwen3.8-27b-q4_k_m.gguf",
            "default_params": {"port": port,
                               "model_path": "/models/Qwen3.8-27B-Q4_K_M.gguf"},
            "api_key": "",
        },
        "ghost": {"name": "Never Up", "model": "ghost.gguf",
                  "default_params": {"port": 45443}},
    }


CLOUD = {
    "together": {"name": "Together", "model": "meta-llama/Llama-3.3-70B",
                 "base_url": "https://api.together.xyz"},
    "anthropic": {"model": "claude-sonnet-4-5",
                  "base_url": "https://api.anthropic.com/v1"},
    "odd": {"model": "local-gateway-model", "base_url": "http://127.0.0.1:4000/v1"},
}


class Oracle:
    """app.py's routes through app.test_client(), with the friend store, HOME,
    the tailscale cache AND the router table's inputs pinned per test."""

    def __init__(self, tmp: Path, monkeypatch, seed_rows):
        tmp.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HOME", str(tmp))
        self.friends = tmp / FRIENDS_REL
        if seed_rows is not None:
            self.friends.parent.mkdir(parents=True, exist_ok=True)
            self.friends.write_text(py_friends_text(seed_rows), encoding="utf-8")
            self.friends.chmod(0o600)
        monkeypatch.setattr(appmod, "FRIENDS_FILE", self.friends)
        monkeypatch.setattr(appmod, "ALERTS_FILE", tmp / "alerts.json")
        monkeypatch.setattr(appmod, "log_issue", lambda *a, **k: None)
        # The 60 s tailscale cache is process-global; every test ships its own
        # stub, so it has to start empty.
        monkeypatch.setattr(appmod, "_ts_cache", {"data": None, "t": 0})
        # app.py freezes DASHBOARD_PORT at import (app.py:67), so whichever
        # module imports app first decides it for the whole session. The parity
        # files pin the env before importing, but only the first one of them
        # counts: a run that starts with another file leaves THIS oracle on :3000,
        # where no serve route matches, and its answer loses dl_urls and the
        # script header's host label while the shell (which reads its own env)
        # keeps both. Pin the constant, not just the env.
        monkeypatch.setattr(appmod, "DASHBOARD_PORT", 3100)
        # The router table's inputs are import-time constants in app.py.
        self.cloud_file = tmp / "cloud.json"
        self.cloud_file.write_text(json.dumps(CLOUD), encoding="utf-8")
        monkeypatch.setattr(appmod, "CLOUD_FILE", self.cloud_file)
        self.client = appmod.app.test_client()

    def pin_master_key(self):
        d = Path(os.environ["HOME"]) / "litellm"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manager.key").write_text(FAKE_MGR_KEY + "\n", encoding="utf-8")

    def snapshot(self):
        if not self.friends.exists():
            return None, None
        st = self.friends.stat()
        return (self.friends.read_text(encoding="utf-8"), stat.S_IMODE(st.st_mode))

    def post(self, route, raw: bytes, headers=None):
        r = self.client.post(route, data=raw, content_type="application/json",
                             headers=headers or {})
        f, m = self.snapshot()
        return {"status": r.status_code, "body": r.data,
                "ctype": r.headers.get("Content-Type", ""),
                "cache": r.headers.get("Cache-Control", ""),
                "nosniff": r.headers.get("X-Content-Type-Options", ""),
                "friends": f, "mode": m}

    def get(self, route, query="", headers=None):
        r = self.client.get(route + (f"?{query}" if query else ""), headers=headers or {})
        f, m = self.snapshot()
        return {"status": r.status_code, "body": r.data,
                "ctype": r.headers.get("Content-Type", ""),
                "cache": r.headers.get("Cache-Control", ""),
                "nosniff": r.headers.get("X-Content-Type-Options", ""),
                "friends": f, "mode": m}


def shell_home(tmp: Path, seed_rows) -> Path:
    home = tmp / "shell-home"
    if seed_rows is not None:
        p = home / FRIENDS_REL
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(py_friends_text(seed_rows), encoding="utf-8")
        p.chmod(0o600)
    d = home / "litellm"
    d.mkdir(parents=True, exist_ok=True)
    (d / "manager.key").write_text(FAKE_MGR_KEY + "\n", encoding="utf-8")
    return home


def shell_services(home: Path, services: dict):
    """The shell reads the router table from its own LLM_MANAGER_CONFIG_DIR, so
    the fixture table goes there — the mirror of the oracle's monkeypatch."""
    cfg = home / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "services.json").write_text(json.dumps(services), encoding="utf-8")
    (cfg / "cloud.json").write_text(json.dumps(CLOUD), encoding="utf-8")


def use_stub_tailscale(tmp_path, monkeypatch):
    stub_dir = make_stub(tmp_path)
    (stub_dir / "serve.txt").write_text(SERVE_TXT, encoding="utf-8")
    monkeypatch.setenv("PATH", str(stub_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TS_STUB_DIR", str(stub_dir))
    monkeypatch.setenv("TS_STUB_LOG", str(tmp_path / "ts.argv"))
    return stub_dir


def run_pair(tmp_path, monkeypatch, raw: bytes, seed_rows, plan, gw_srv,
             services=None):
    """Same request bytes, same store seed, same gateway plan, same tailscale
    stub, same router table: oracle first, then the shell."""
    use_stub_tailscale(tmp_path, monkeypatch)
    services = services if services is not None else card_services(1)
    # The oracle's SERVICES snapshot is a module global in app.py.
    monkeypatch.setattr(appmod, "SERVICES", services)

    o = Oracle(tmp_path / "oracle", monkeypatch, seed_rows)
    o.pin_master_key()
    if gw_srv is not None:
        gw_srv.plan, gw_srv.hits = plan, []
    oracle = o.post(FRIEND_ROUTE, raw)
    o_hits = list(gw_srv.hits) if gw_srv is not None else []

    home = shell_home(tmp_path, seed_rows)
    shell_services(home, services)
    be = BellBackend()
    sh = Shell(home, be.origin)
    try:
        if gw_srv is not None:
            gw_srv.hits = []
        shell = sh.post(FRIEND_ROUTE, raw)
        s_hits = list(gw_srv.hits) if gw_srv is not None else []
        p = home / FRIENDS_REL
        shell["friends"] = p.read_text(encoding="utf-8") if p.exists() else None
        shell["mode"] = stat.S_IMODE(p.stat().st_mode) if p.exists() else None
        shell["relay_hits"] = list(be.hits)
    finally:
        sh.stop()
        be.close()
    oracle["relay_hits"] = []
    return oracle, shell, o_hits, s_hits


CREATED_RE = re.compile(r'"created":\s*"([^"]*)"')


def assert_created_shape(oracle, shell):
    """The mask hides each engine's own clock, so pin the shape it hides: the same
    ISO-8601 UTC form, two minutes apart at most."""
    o = CREATED_RE.findall(oracle["body"].decode())
    s = CREATED_RE.findall(shell["body"].decode())
    # an error envelope has no stamp at all; whatever count one side has, the
    # other has to match.
    assert len(o) == len(s), (o, s)
    if not o:
        return
    for stamp in (o[0], s[0]):
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00", stamp), stamp
    import calendar
    import time
    # The offset was just pinned by the fullmatch, so drop it before parsing —
    # time.strptime has no %z that accepts '+00:00' portably across versions.
    both = [calendar.timegm(time.strptime(x[:19], "%Y-%m-%dT%H:%M:%S"))
            for x in (o[0], s[0])]
    assert abs(both[0] - both[1]) < 120, (o[0], s[0])


def assert_pair(oracle, shell):
    assert_created_shape(oracle, shell)
    assert shell["status"] == oracle["status"], (shell["status"], oracle["status"])
    assert mask(shell["body"]) == mask(oracle["body"]), (
        shell["body"], oracle["body"])
    assert shell["ctype"] == oracle["ctype"]
    assert mask(shell["friends"]) == mask(oracle["friends"])
    assert shell["mode"] == oracle["mode"], (shell["mode"], oracle["mode"])
    assert shell["relay_hits"] == [], shell["relay_hits"]


def assert_get_pair(oracle, shell, masked=False):
    assert shell["status"] == oracle["status"], (shell["status"], oracle["status"])
    if masked:
        # a GET that minted a `dl` puts a random token in the BODY too, so only
        # the token positions may differ.
        assert mask(shell["body"]) == mask(oracle["body"]), (
            shell["body"][:400], oracle["body"][:400])
    else:
        assert shell["body"] == oracle["body"], (shell["body"][:400], oracle["body"][:400])
    assert shell["ctype"] == oracle["ctype"]
    # The shell stamps `Cache-Control: no-cache` shell-wide (lib.rs l.312, mirroring
    # what the Werkzeug-served dashboard sends) wherever a route set nothing. That
    # is an accepted divergence already in force for N.1's GET; everywhere app.py
    # DOES name a policy — `no-store` on /api/fs — the shell has to say the same.
    if oracle["cache"]:
        assert shell["cache"] == oracle["cache"], (shell["cache"], oracle["cache"])
    else:
        assert shell["cache"] in ("", "no-cache"), (shell["cache"], oracle["cache"])
    assert shell["nosniff"] == oracle["nosniff"]


def shell_get(home, route, query=""):
    be = BellBackend()
    sh = Shell(home, be.origin)
    try:
        r = requests.get(sh.origin + route + (f"?{query}" if query else ""), timeout=20)
        p = home / FRIENDS_REL
        text = p.read_text(encoding="utf-8") if p.exists() else None
        return {"status": r.status_code, "body": r.content,
                "ctype": r.headers.get("Content-Type", ""),
                "cache": r.headers.get("Cache-Control", ""),
                "nosniff": r.headers.get("X-Content-Type-Options", ""),
                "friends": text, "relay_hits": list(be.hits)}
    finally:
        sh.stop()
        be.close()


def shell_get_headers(home, route, headers):
    be = BellBackend()
    sh = Shell(home, be.origin)
    try:
        r = requests.get(sh.origin + route, headers=headers, timeout=20)
        return {"status": r.status_code, "body": r.content,
                "ctype": r.headers.get("Content-Type", "")}
    finally:
        sh.stop()
        be.close()


# ---------------------------------------------------------------------------
# the mint
# ---------------------------------------------------------------------------

def test_mint_writes_the_same_row_urls_and_script(tmp_path, monkeypatch, gw):

    if gw is None:
        pytest.skip("needs the stub gateway: a live one returns a "
                    "different key per mint, so the two bodies can "
                    "never match byte for byte")
    """Wildcard allowlist, so the name the script bakes has to come out of the
    router table's fallback chain, and the gateway sees the same payload."""
    raw = json.dumps({"name": "Ana Ruiz", "rpm": 7}).encode()
    oracle, shell, o_hits, s_hits = run_pair(
        tmp_path, monkeypatch, raw, [], GW_OK, gw, services=card_services(1))
    assert_pair(oracle, shell)
    assert s_hits == o_hits, (s_hits, o_hits)
    if gw is None:
        pytest.skip("the hit-shape and body assertions below need the stub's "
                    "scripted gateway answer; the pair comparison above ran "
                    "against the real gateway's refusal")
    body = json.loads(oracle["body"])
    assert body["success"] is True
    assert body["friend"]["name"] == "Ana Ruiz"
    assert body["friend"]["viking_user"] == "ana-ruiz"
    assert body["friend"]["rpm"] == 7
    # The gateway payload the stub recorded is app.py's, key for key.
    method, path, auth, sent = o_hits[0]
    assert (method, path) == ("POST", "/key/generate")
    assert auth == "Bearer " + FAKE_MGR_KEY
    assert json.loads(sent) == {"key_alias": "friend-ana-ruiz", "models": ["*"],
                                "rpm_limit": 7}
    # dl_urls only exist because the stub serves the dashboard port.
    dl = json.loads(oracle["friends"])[0]["dl"]
    assert body["dl_urls"] == {
        "windows": f"https://{BOX}:3100/api/fs/ana-ruiz/{dl}.ps1",
        "linux": f"https://{BOX}:3100/api/fs/ana-ruiz/{dl}.sh",
    }
    # The script carries the fallback model name (no non-internal service route
    # is listening), the memory URL from the 1935 row, and the note line.
    script = body["script"]
    assert script.startswith("#!/usr/bin/env bash")
    # the row in front of the model port is the bare `https://{BOX}` route, so
    # the URL carries no port of its own (the fallback rule only fires when the
    # matched row names one).
    assert f"export FM_MODEL_URL=\"https://{BOX}/v1\"" in script
    assert f"export FM_VIKING_URL=\"https://{BOX}:19443\"" in script
    assert "export FM_MODEL_NAME=\"cloud-together\"" in script
    assert ("# cloud-together = Together; meta-llama/Llama-3.3-70B; cloud endpoint"
                " | cloud-anthropic = claude-sonnet-4-5; cloud endpoint"
                " | cloud-odd = local-gateway-model; cloud endpoint") in script
    # the row's key order is part of the file's bytes
    assert list(json.loads(oracle["friends"])[0]) == [
        "id", "name", "viking_user", "secret", "litellm_key", "litellm_hash",
        "models", "rpm", "dl", "created"]
    assert oct(oracle["mode"]) == "0o600"


def test_mint_expands_a_card_name_to_both_names(tmp_path, monkeypatch, gw):

    if gw is None:
        pytest.skip("needs the stub gateway: a live one returns a "
                    "different key per mint, so the two bodies can "
                    "never match byte for byte")
    """A listening card is named twice — `svc-<key>` plus its readable alias —
    and the alias must not shadow a cloud route."""
    card = ServedCard(["qwen3.8-27b-iq3_xxs.gguf"])
    t = threading.Thread(target=card.serve_forever, daemon=True)
    t.start()
    try:
        raw = json.dumps({"name": "Ana Ruiz", "models": ["svc-big"]}).encode()
        oracle, shell, o_hits, s_hits = run_pair(
            tmp_path, monkeypatch, raw, [], GW_OK, gw,
            services=card_services(card.origin()))
        assert_pair(oracle, shell)
        if gw is None:
            pytest.skip("needs the stub gateway to read back the allowlist")
        sent = json.loads(o_hits[0][3])
        # readable alias FIRST, then the internal name (both are valid routes)
        assert sent["models"] == ["big-card", "svc-big"]
        script = json.loads(oracle["body"])["script"]
        assert 'export FM_MODEL_NAME="big-card"' in script
        # `served as <id>` comes from the engine's own /v1/models answer, and
        # the files list is default_params.model_path then model_file.
        assert ("# big-card = Big Box; Qwen3.8-27B-Q4_K_M.gguf; served as "
                "qwen3.8-27b-iq3_xxs.gguf; file /models/Qwen3.8-27B-Q4_K_M.gguf; "
                "file /data/models/qwen3.8-27b-q4_k_m.gguf; port "
                + str(card.origin())) in script
        # the shell probed the engine the same way: one GET /v1/models per
        # router-table build, no other path, no Authorization (empty api_key)
        assert card.hits and all(h[1] == "/v1/models" and h[2] == ""
                                 for h in card.hits)
    finally:
        card.shutdown()


def test_mint_refuses_a_duplicate_slug_and_an_empty_name(tmp_path, monkeypatch, gw):
    raw = json.dumps({"name": "Ana Ruiz"}).encode()
    oracle, shell, _, _ = run_pair(tmp_path, monkeypatch, raw, [ROW_SEED],
                                   GW_OK, gw, services=card_services(1))
    assert_pair(oracle, shell)
    assert oracle["status"] == 409
    assert b"a friend named ana-ruiz already exists" in oracle["body"]

    raw = json.dumps({"name": "   "}).encode()
    oracle, shell, _, _ = run_pair(tmp_path, monkeypatch, raw, [], GW_OK, gw,
                                   services=card_services(1))
    assert_pair(oracle, shell)
    assert oracle["status"] == 400
    assert b"name is required" in oracle["body"]


def test_mint_name_shapes_slug_rpm_and_model_list(tmp_path, monkeypatch, gw):

    if gw is None:
        pytest.skip("needs the stub gateway: a live one returns a "
                    "different key per mint, so the two bodies can "
                    "never match byte for byte")
    """`_friend_slug` is ASCII-only, `int(rpm)` only for real numbers > 0, and
    the allowlist is `str(m)[:128]` of truthy items, capped at 20."""
    body = {"name": "  Hélène  Q4  ", "rpm": "12",
            "models": [None, "", "svc-big", "x" * 200] + ["y"] * 30}
    # (the list is filtered, each item `str(m)[:128]`, capped at 20, and only then
    # sibling-expanded — which dedupes, so the count is pinned separately below)
    raw = json.dumps(body).encode()
    oracle, shell, o_hits, s_hits = run_pair(
        tmp_path, monkeypatch, raw, [], GW_OK, gw, services=card_services(1))
    assert_pair(oracle, shell)
    if gw is None:
        pytest.skip("the allowlist assertions need the stub's recorded request")
    assert json.loads(oracle["body"])["friend"]["viking_user"] == "h-l-ne-q4"
    sent = json.loads(o_hits[0][3])
    assert sent["rpm_limit"] == 30                     # a numeric STRING is not a number
    # truthy filter, per-item [:128], then dedupe inside the sibling expansion
    assert sent["models"] == ["svc-big", "x" * 128, "y"]

    # the [:20] cap, with names distinct so the dedupe cannot hide it
    raw2 = json.dumps({"name": "Cap Test",
                       "models": [f"m{i}" for i in range(25)]}).encode()
    o2, s2, o2_hits, _ = run_pair(tmp_path, monkeypatch, raw2, [], GW_OK, gw,
                                  services=card_services(1))
    assert_pair(o2, s2)
    assert [m for m in json.loads(o2_hits[0][3])["models"]] == [f"m{i}" for i in range(20)]


# ---------------------------------------------------------------------------
# the script GET
# ---------------------------------------------------------------------------

def test_script_get_matches_for_bash_and_powershell(tmp_path, monkeypatch, gw):
    """The seeded row already carries a `dl`, so nothing is written; the script
    bytes must be identical, both platforms."""
    card = ServedCard(["qwen3.8-27b-iq3_xxs.gguf"])
    t = threading.Thread(target=card.serve_forever, daemon=True)
    t.start()
    try:
        services = card_services(card.origin())
        monkeypatch.setattr(appmod, "SERVICES", services)
        use_stub_tailscale(tmp_path, monkeypatch)
        bodies = {}
        for query in (f"id=fr-0ldrow00&platform=linux",
                      f"id=fr-0ldrow00&platform=windows",
                      f"id=fr-0ldrow00"):
            o = Oracle(tmp_path / "oracle", monkeypatch, [ROW_SEED])
            oracle = o.get(SCRIPT_ROUTE, query)
            assert oracle["status"] == 200, oracle["body"][:400]
            shell = shell_get(_shell_ready(tmp_path, services), SCRIPT_ROUTE, query)
            assert_get_pair(oracle, shell)
            assert shell["relay_hits"] == []
            assert shell["friends"] == oracle["friends"], "a GET must not rewrite the store"
            bodies[query] = json.loads(oracle["body"])["script"]
        # the model URL comes from the row in front of the model port; the header
        # label comes from the dashboard's row, which does carry :3100
        bash = bodies[f"id=fr-0ldrow00&platform=linux"]
        ps = bodies[f"id=fr-0ldrow00&platform=windows"]
        assert bodies["id=fr-0ldrow00"] == bash, "anything but windows stays bash"
        assert bash.startswith("#!/usr/bin/env bash")
        assert f"export FM_MODEL_URL=\"https://{BOX}/v1\"" in bash
        assert f"export FM_VIKING_URL=\"https://{BOX}:19443\"" in bash
        assert f"# Hermes friend setup for Ana Ruiz on {BOX}:3100" in bash
        assert not ps.startswith("#!")
        assert f"$ModelUrl   = 'https://{BOX}/v1'" in ps
        assert f"$ModelKey   = '{SEED_KEY}'" in ps
        assert f"$VikingUrl  = 'https://{BOX}:19443'" in ps
        assert f"$VikingUser = 'ana-ruiz'" in ps
        assert f"$VikingKey  = '{SEED_SECRET}'" in ps
    finally:
        card.shutdown()


def _shell_ready(tmp_path, services) -> Path:
    home = shell_home(tmp_path, [ROW_SEED])
    shell_services(home, services)
    return home


def test_script_get_mints_a_dl_token_for_an_old_row(tmp_path, monkeypatch, gw):
    """`_friend_with_dl` writes during a GET: the token must appear in the
    response's dl_urls AND in the rewritten store, once."""
    use_stub_tailscale(tmp_path, monkeypatch)
    monkeypatch.setattr(appmod, "SERVICES", card_services(1))
    o = Oracle(tmp_path / "oracle", monkeypatch, [ROW_NO_DL])
    oracle = o.get(SCRIPT_ROUTE, "id=fr-0ldrow00")
    assert oracle["status"] == 200
    home = _shell_ready(tmp_path, card_services(1))
    shell = shell_get(home, SCRIPT_ROUTE, "id=fr-0ldrow00")
    assert_get_pair(oracle, shell, masked=True)
    assert oracle["friends"] is not None and shell["friends"] is not None
    tok_o = json.loads(oracle["friends"])[0]["dl"]
    tok_s = json.loads(shell["friends"])[0]["dl"]
    assert re.fullmatch(r"[abcdefghjkmnpqrstuvwxyz23456789]{10}", tok_o)
    # each engine mints its own random token; the SHAPE and where it lands is
    # what has to agree, not the value.
    assert re.fullmatch(r"[abcdefghjkmnpqrstuvwxyz23456789]{10}", tok_s)
    for got, tok in ((oracle, tok_o), (shell, tok_s)):
        assert f"/api/fs/ana-ruiz/{tok}.sh" in got["body"].decode()
    assert oct(stat.S_IMODE(o.friends.stat().st_mode)) == "0o600"


@pytest.mark.skipif(os.geteuid() == 0,
                    reason="uid 0 in a user namespace keeps a 0555 store dir "
                           "writable (CAP_DAC_OVERRIDE); run unsandboxed")
def test_script_get_on_an_unwritable_store_refuses_the_link(tmp_path, monkeypatch, gw):
    """That GET writes. app.py's `_friend_with_dl` calls `_friends_save` with no
    try/except, so a store directory that refuses the rename raises into the
    route and the answer is the crash envelope naming the OSError subclass.
    The shell swallowed the same error with `.ok()` and returned 200 with a
    dl_url whose token was never stored — the link it printed 404'd forever and
    no error was ever raised, so a broken store was invisible from the UI."""
    use_stub_tailscale(tmp_path, monkeypatch)
    monkeypatch.setattr(appmod, "SERVICES", card_services(1))
    o = Oracle(tmp_path / "oracle", monkeypatch, [ROW_NO_DL])
    # Not `_shell_ready`: that seeds a row which ALREADY has a dl token, and a
    # row with a token never writes, so there would be no failure to compare.
    home = shell_home(tmp_path, [ROW_NO_DL])
    shell_services(home, card_services(1))
    # Both write strategies have to be blocked: app.py opens the file in place
    # (needs the FILE unwritable), the shell writes a temp and renames over
    # (needs the DIRECTORY unwritable). Blocking only one side would compare a
    # 500 against a 200 and call it parity.
    store_dirs = [o.friends.parent, (home / FRIENDS_REL).parent]
    for p in (o.friends, home / FRIENDS_REL):
        p.chmod(0o444)
    for d in store_dirs:
        d.chmod(0o555)
    try:
        oracle = o.get(SCRIPT_ROUTE, "id=fr-0ldrow00")
        shell = shell_get(home, SCRIPT_ROUTE, "id=fr-0ldrow00")
    finally:
        for d in store_dirs:
            d.chmod(0o755)
        for p in (o.friends, home / FRIENDS_REL):
            p.chmod(0o600)
    assert oracle["status"] == 500, oracle["body"][:300]
    assert b"PermissionError" in oracle["body"], oracle["body"][:300]
    assert_get_pair(oracle, shell)
    for got in (oracle, shell):
        assert "dl" not in json.loads(got["friends"])[0], got["friends"][:200]


def test_script_get_missing_id_and_garbage_store(tmp_path, monkeypatch, gw):
    use_stub_tailscale(tmp_path, monkeypatch)
    monkeypatch.setattr(appmod, "SERVICES", card_services(1))
    for seed, label in (([ROW_SEED], "no such id"), (["not a dict"], "bad row")):
        o = Oracle(tmp_path / "oracle", monkeypatch, seed)
        oracle = o.get(SCRIPT_ROUTE, "id=nope")
        home = _shell_ready(tmp_path, card_services(1))
        (home / FRIENDS_REL).write_text(json.dumps(seed, indent=1), encoding="utf-8")
        shell = shell_get(home, SCRIPT_ROUTE, "id=nope")
        assert_get_pair(oracle, shell)
        assert oracle["status"] in (404, 500), (label, oracle["status"])


# ---------------------------------------------------------------------------
# GET /api/fs/<slug>/<token>.<ext>
# ---------------------------------------------------------------------------

def test_fs_serves_the_two_script_shapes_for_the_right_token(tmp_path, monkeypatch, gw):
    use_stub_tailscale(tmp_path, monkeypatch)
    services = card_services(1)
    monkeypatch.setattr(appmod, "SERVICES", services)
    got = {}
    for spec in (f"{SEED_DL}.sh", f"{SEED_DL}.ps1", f"{SEED_DL}.bash"):
        o = Oracle(tmp_path / "oracle", monkeypatch, [ROW_SEED])
        oracle = o.get(f"/api/fs/ana-ruiz/{spec}")
        shell = shell_get(_shell_ready(tmp_path, services), f"/api/fs/ana-ruiz/{spec}")
        assert_get_pair(oracle, shell)
        assert oracle["status"] == 200
        assert oracle["ctype"].startswith("text/plain")
        assert oracle["cache"] == "no-store"
        assert oracle["nosniff"] == "nosniff"
        got[spec.rsplit(".", 1)[1]] = oracle["body"].decode()
    # .sh/.bash get the bash script (shebang first); .ps1 gets PowerShell
    assert got["sh"].startswith("#!/usr/bin/env bash")
    assert got["bash"] == got["sh"]
    assert got["ps1"].startswith("# Hermes friend setup for")
    assert "$VikingUser = 'ana-ruiz'" in got["ps1"]
    assert "export FM_VIKING_USER=" in got["sh"]


def test_fs_rejects_wrong_token_unknown_ext_and_unknown_slug(tmp_path, monkeypatch, gw):
    """An unknown extension has to be indistinguishable from a wrong token, and
    a row matched by NAME works the same as one matched by viking_user."""
    use_stub_tailscale(tmp_path, monkeypatch)
    services = card_services(1)
    monkeypatch.setattr(appmod, "SERVICES", services)
    for spec in ("notatoken9.sh", f"{SEED_DL}.com", "qrtwxyz235.ps1",
                 f"{SEED_DL[:5]}.sh", f"{SEED_DL}."):
        o = Oracle(tmp_path / "oracle", monkeypatch, [ROW_SEED])
        oracle = o.get(f"/api/fs/ana-ruiz/{spec}")
        shell = shell_get(_shell_ready(tmp_path, services), f"/api/fs/ana-ruiz/{spec}")
        assert_get_pair(oracle, shell, masked=True)
        assert oracle["status"] == 404, (spec, oracle["status"])
        # the route ran _friend_with_dl before the token compare, so both stores
        # gained a dl token; the SHAPE has to match, not the value.
        assert mask(shell["friends"]) == mask(oracle["friends"])
    # the name form resolves to the same row, and its token still gates it
    o = Oracle(tmp_path / "oracle", monkeypatch, [ROW_SEED])
    oracle = o.get(f"/api/fs/ana-ruiz/{SEED_DL}.sh")
    shell = shell_get(_shell_ready(tmp_path, services), f"/api/fs/ana-ruiz/{SEED_DL}.sh")
    assert_get_pair(oracle, shell)
    assert oracle["status"] == 200


def test_fs_runs_the_front_door_but_not_the_token_gate(tmp_path, monkeypatch, gw):
    """No Manager token is asked for — that is the design — but a cross-site
    Origin must be refused, and it is refused before anything is read."""
    use_stub_tailscale(tmp_path, monkeypatch)
    services = card_services(1)
    monkeypatch.setattr(appmod, "SERVICES", services)
    bad = {"Origin": "https://evil.example"}
    o = Oracle(tmp_path / "oracle", monkeypatch, [ROW_SEED])
    oracle = o.get(f"/api/fs/ana-ruiz/{SEED_DL}.sh", headers=bad)
    shell = shell_get_headers(_shell_ready(tmp_path, services),
                              f"/api/fs/ana-ruiz/{SEED_DL}.sh", bad)
    assert shell["status"] == oracle["status"] == 403, (shell["status"], oracle["status"])
    assert shell["body"] == oracle["body"]
    # and the unauthenticated (token-less) fetch succeeds
    ok = shell_get(_shell_ready(tmp_path, services), f"/api/fs/ana-ruiz/{SEED_DL}.sh")
    assert ok["status"] == 200