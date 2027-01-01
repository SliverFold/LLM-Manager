"""N.2a parity: POST /api/model-access/key (the mint) answered by the Rust shell.

  POST /api/model-access/key   app.py l.7302

The mint is the route behind the model-access QR code, so what has to match is
not just the JSON answer but the PAIRING LINK string and the pairing store that
gets written next to it:

* `pair_uri` is `hermes://connect?url=&token=&label=&json=` built with
  `urllib.parse.quote(x, safe='')` — '/' and ':' and the JSON's own quotes all
  become %XX, UPPER-case hex, and the `json=` payload is `json.dumps` with
  ensure_ascii left at its default (True), so a non-ASCII label reaches the QR
  as %5Cu00e4, not as a raw UTF-8 byte.
* The label is `re.match(r'https?://([^./]+)', serve_url)`: greedy up to the
  first '.' or '/'. `http://127.0.0.1:4000` therefore labels as '127' and an
  IPv6 host (no '.', no '/') labels as its whole bracketed form.
* `model` inside the payload is the single model only when exactly one non-'*'
  model survives `[x for x in models if x and x != '*']` — the filter runs on
  the RAW item, so None drops out instead of becoming the string 'None'.
* `if not data:` on the gateway answer: a 200 whose body is `{}` is a 409 whose
  message is the empty string.
* This LiteLLM build returns no token hash from /key/generate, so app.py derives
  `hashed = sha256(plaintext)` — and uses that hash as the store key.
* The pairing record is `json.dumps(rec, indent=1)` (ensure_ascii default) into
  ~/.local/share/llm-manager/model-access-pairing.json, mode 0600, inside
  `except OSError: pass`: an unwritable store must not undo a minted key.
* `int(v)` on rpm/tpm only for real numbers > 0 — a numeric STRING and `true`
  are both ignored, and 0 or -5 leave the field off entirely.
* `serve0` picks the row whose `target` contains ':<port>' first, then the one
  whose `port` equals the port AS A STRING.

Modes: identical to N.1. Stub mode when the gateway port is free (run this file
inside a private network namespace to get it on a box that runs a real gateway:
  unshare -rn bash -c 'ip link set lo up; exec pytest tests/test_shell_parity_phase_n2a.py'
), live mode against the real gateway with a fake master key pinned in both
sandboxed HOMEs, which pins the refusal bytes instead.

Run: .venv/bin/python -m pytest tests/test_shell_parity_phase_n2a.py
"""
import json
import os
import re
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_shell_parity_phase_n1 import (  # noqa: E402
    FAKE_MGR_KEY,
    MA_PORT,
    BellBackend,
    Gateway,
    Shell,
    appmod,
    gw,
    gw_down,
    port_free,
)
from test_shell_parity_phase_j1 import make_stub  # noqa: E402

KEY_ROUTE = "/api/model-access/key"
PAIR_REL = ".local/share/llm-manager/model-access-pairing.json"

# Built at runtime so no secret-shaped literal ever lands in this file.
PLAIN = "pk" + "-mint-parity-" + "plain1"
HASH1 = "ha" + "sh-mint-1"
HASH2 = "ha" + "sh-mint-2"


CREATED_RE = re.compile(r'"created": "[^"]*"')


def norm_pairs(text):
    """The record's `created` stamp is each engine's own now(), a second apart.
    Compare its FORMAT separately; the rest of the file must be identical."""
    if text is None:
        return None
    return CREATED_RE.sub('"created": "@@NOW@@"', text)


def pairs_text(rec: dict) -> str:
    """Exactly app.py's `_ma_pairs_save`: json.dumps(rec, indent=1), no newline."""
    return json.dumps(rec, indent=1)


PAIR_SEEDS = {
    "missing": None,
    "empty": pairs_text({}),
    "one": pairs_text({HASH1: {"alias": "Old", "key": "oldkey", "models": ["*"],
                               "created": "2027-01-01T00:00:00+00:00"}}),
    "garbage": "not json",
    "obj_not_dict": '[1, 2]',
}


class OracleMint:
    """app.py's route through app.test_client(), with HOME, the pairing store
    and the tailscale cache pinned."""

    def __init__(self, tmp: Path, monkeypatch, seed_key: str):
        tmp.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HOME", str(tmp))
        self.pairs = tmp / PAIR_REL
        self._seed(self.pairs, seed_key)
        # MA_PAIR_FILE is a module constant computed at import time.
        monkeypatch.setattr(appmod, "MA_PAIR_FILE", self.pairs)
        monkeypatch.setattr(appmod, "ALERTS_FILE", tmp / "alerts.json")
        monkeypatch.setattr(appmod, "log_issue", lambda *a, **k: None)
        # Both engines must ask tailscale the same way in this test: the oracle
        # is in-process and may hold a warm 60-second cache from another file.
        monkeypatch.setattr(appmod, "_ts_cache", {"data": None, "t": 0})
        self.client = appmod.app.test_client()

    @staticmethod
    def _seed(path: Path, seed_key: str) -> None:
        if PAIR_SEEDS[seed_key] is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(PAIR_SEEDS[seed_key], encoding="utf-8")
        path.chmod(0o600)

    def pin_master_key(self) -> None:
        d = Path(os.environ["HOME"]) / "litellm"
        d.mkdir(parents=True, exist_ok=True)
        (d / "manager.key").write_text(FAKE_MGR_KEY + "\n", encoding="utf-8")

    def snapshot(self):
        if not self.pairs.exists():
            return None, None
        st = self.pairs.stat()
        return self.pairs.read_text(encoding="utf-8"), stat.S_IMODE(st.st_mode)

    def post(self, route: str, raw: bytes):
        r = self.client.post(route, data=raw, content_type="application/json")
        text, mode = self.snapshot()
        return {"status": r.status_code, "body": r.data,
                "ctype": r.headers.get("Content-Type", ""),
                "pairs": text, "mode": mode}


def shell_home_mint(tmp: Path, seed_key: str) -> Path:
    home = tmp / "shell-home"
    OracleMint._seed(home / PAIR_REL, seed_key)
    d = home / "litellm"
    d.mkdir(parents=True, exist_ok=True)
    (d / "manager.key").write_text(FAKE_MGR_KEY + "\n", encoding="utf-8")
    return home


def shell_snapshot(home: Path):
    path = home / PAIR_REL
    if not path.exists():
        return None, None
    st = path.stat()
    return path.read_text(encoding="utf-8"), stat.S_IMODE(st.st_mode)


def run_pair(tmp_path, monkeypatch, raw: bytes, seed_key: str, plan, gw_srv):
    """Same request bytes, same pairing seed, same gateway plan, same tailscale
    stub: oracle first, then the shell. Returns both engines' observations."""
    stub_dir = make_stub(tmp_path)
    argv_log = str(tmp_path / "ts.argv")
    monkeypatch.setenv("PATH", str(stub_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("TS_STUB_DIR", str(stub_dir))
    monkeypatch.setenv("TS_STUB_LOG", argv_log)

    o = OracleMint(tmp_path / "oracle", monkeypatch, seed_key)
    o.pin_master_key()
    if gw_srv is not None:
        gw_srv.plan = plan
        gw_srv.hits = []
    oracle = o.post(KEY_ROUTE, raw)
    o_hits = list(gw_srv.hits) if gw_srv is not None else []

    home = shell_home_mint(tmp_path, seed_key)
    be = BellBackend()
    sh = Shell(home, be.origin)
    try:
        if gw_srv is not None:
            gw_srv.hits = []
        shell = sh.post(KEY_ROUTE, raw)
        s_hits = list(gw_srv.hits) if gw_srv is not None else []
        shell["pairs"], shell["mode"] = shell_snapshot(home)
        shell["relay_hits"] = list(be.hits)
    finally:
        sh.stop()
        be.close()
    oracle["relay_hits"] = []
    return oracle, shell, o_hits, s_hits


def assert_pair(oracle, shell, o_hits, s_hits):
    assert shell["status"] == oracle["status"], (shell["status"], oracle["status"])
    assert shell["body"] == oracle["body"], (shell["body"], oracle["body"])
    assert shell["ctype"] == oracle["ctype"]
    assert norm_pairs(shell["pairs"]) == norm_pairs(oracle["pairs"])
    assert shell["mode"] == oracle["mode"], (oct(shell["mode"] or 0),
                                             oct(oracle["mode"] or 0))
    # the write never travels to the Python backend
    assert shell["relay_hits"] == []
    # In stub mode the gateway saw the same method, path, bearer and REQUEST
    # BYTES on both sides; in live mode both lists are empty (nothing was
    # intercepted), which is also equality.
    assert s_hits == o_hits, (s_hits, o_hits)


# ---------------------------------------------------------------------------
# the success path
# ---------------------------------------------------------------------------

GW_OK = [(200, json.dumps({
    "key": PLAIN,
    "key_info": {"token": HASH1, "models": ["qwen3-8"], "key_alias": "Studio"},
}).encode())]


def test_mint_success_token_and_pairing_file(tmp_path, monkeypatch, gw):
    raw = json.dumps({"alias": "Studio", "models": ["qwen3-8"]}).encode()
    oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch, raw, "missing",
                                          GW_OK, gw)
    assert_pair(oracle, shell, oh, sh_hits)
    if gw is None:
        pytest.skip("this case asserts what the SCRIPTED gateway said; the pair "
                    "comparison above already ran against the real gateway's "
                    "refusal")
    body = json.loads(oracle["body"])
    assert body["success"] is True and body["key"] == PLAIN
    assert body["token"] == HASH1 and body["alias"] == "Studio"
    # the pairing link the QR encodes, byte for byte
    assert body["pair_uri"].startswith("hermes://connect?url=")
    assert "token=" + PLAIN in body["pair_uri"]
    assert oracle["pairs"] is not None and HASH1 in oracle["pairs"]
    assert oct(oracle["mode"]) == "0o600"
    stamp = json.loads(oracle["pairs"])[HASH1]["created"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", stamp), stamp
    assert json.loads(oracle["pairs"])[HASH1]["key"] == PLAIN


def test_mint_derives_hash_when_gateway_gives_none(tmp_path, monkeypatch, gw):
    plan = [(200, json.dumps({"key": PLAIN,
                              "key_info": {"models": ["a", "b"]}}).encode())]
    raw = json.dumps({"alias": "derived"}).encode()
    oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch, raw, "empty",
                                          plan, gw)
    assert_pair(oracle, shell, oh, sh_hits)
    if gw is None:
        pytest.skip("the derived-hash case needs the stub's scripted answer")
    import hashlib
    body = json.loads(oracle["body"])
    assert body["token"] == hashlib.sha256(PLAIN.encode()).hexdigest()
    # two models -> the payload's model field is empty, not a joined list
    assert "%22model%22%3A%20%22%22" in body["pair_uri"]


def test_mint_merges_into_an_existing_store_in_order(tmp_path, monkeypatch, gw):
    """A new hash APPENDS; re-minting under a hash that is already in the store
    REPLACES that slot in place (Python's `rec[h] = {}` keeps insertion order)."""
    plan = [(200, json.dumps({"key": PLAIN, "key_info": {"token": HASH2}}).encode())]
    raw = json.dumps({"alias": "Second"}).encode()
    oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch, raw, "one",
                                          plan, gw)
    assert_pair(oracle, shell, oh, sh_hits)
    if gw is None:
        pytest.skip("the merge order needs a scripted second hash")
    rec = json.loads(oracle["pairs"])
    assert list(rec) == [HASH1, HASH2], list(rec)

    # same hash as the seeded row: one slot, updated in place
    o2 = OracleMint(tmp_path / "oracle-same", monkeypatch, "one")
    o2.pin_master_key()
    if gw is not None:
        gw.plan = GW_OK
        gw.hits = []
    again = o2.post(KEY_ROUTE, raw)
    assert again["status"] == 200, again["body"]
    assert list(json.loads(again["pairs"])) == [HASH1]
    assert json.loads(again["pairs"])[HASH1]["alias"] == "Second"


# ---------------------------------------------------------------------------
# the gateway's answer shapes
# ---------------------------------------------------------------------------

def test_mint_empty_object_body_is_a_409_with_an_empty_message(
        tmp_path, monkeypatch, gw):
    for body in (b"{}", b"[]", b"null", b"0", b'""'):
        raw = json.dumps({"alias": "x"}).encode()
        oracle, shell, oh, sh_hits = run_pair(
            tmp_path, monkeypatch, raw, "missing", [(200, body)], gw)
        assert_pair(oracle, shell, oh, sh_hits)
    if gw is None:
        pytest.skip("a scripted 200-with-{} is what the stub can send")
    assert json.loads(oracle["body"]) == {"success": False, "message": ""}


def test_mint_gateway_refusal_reaches_the_message(tmp_path, monkeypatch, gw):
    plan = [(401, json.dumps({"error": {"message": "nope"}}).encode())]
    raw = json.dumps({"alias": "x"}).encode()
    oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch, raw, "missing",
                                          plan, gw)
    assert_pair(oracle, shell, oh, sh_hits)
    if gw is not None:
        assert json.loads(oracle["body"])["message"].startswith("gateway refused")
        assert oracle["pairs"] is None


def test_mint_gateway_down_never_writes_a_record(tmp_path, monkeypatch, gw_down):
    raw = json.dumps({"alias": "down"}).encode()
    oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch, raw, "one",
                                          GW_OK, gw_down)
    assert_pair(oracle, shell, oh, sh_hits)
    assert oracle["status"] == 409
    # app.py's message carries an EM DASH, not a hyphen
    assert "\u2014" in json.loads(oracle["body"])["message"]
    assert oracle["pairs"] == PAIR_SEEDS["one"]


# ---------------------------------------------------------------------------
# the argument rules, seen in the bytes sent to the gateway
# ---------------------------------------------------------------------------

ALIASES = [
    b'{"alias": "  padded  "}',
    b'{"alias": ""}',
    b'{"alias": null}',
    b'{"alias": 0}',
    b'{"alias": false}',
    b'{"alias": 12}',
    b'{"alias": ["a", "b"]}',
    b'{"alias": "' + b"z" * 80 + b'"}',
    b'{"alias": "\\u00e9 \\u2014 \\u65e5\\u672c"}',
    b'{"alias": "a\\u00a0b\\u2003c"}',
    b'{}',
    b'not json',
    b'null',
    b'"just a string"',
]


def test_alias_rules(tmp_path, monkeypatch, gw):
    for raw in ALIASES:
        oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch, bytes(raw),
                                              "missing", GW_OK, gw)
        assert_pair(oracle, shell, oh, sh_hits)
    # the LAST case above is a truthy non-object body: app.py's `body.get(...)`
    # raises AttributeError, and both engines answer with the same 500.
    assert oracle["status"] == 500, oracle["body"]
    assert shell["status"] == 500
    assert b"Internal Server Error" in oracle["body"][:400] or b"Internal" in shell["body"]


def test_models_and_limits_reach_the_gateway_byte_for_byte(tmp_path, monkeypatch, gw):
    bodies = [
        json.dumps({"alias": "m", "models": ["x", 5, {"k": 1}, None, True]}).encode(),
        json.dumps({"alias": "m", "models": []}).encode(),
        json.dumps({"alias": "m", "models": "notalist"}).encode(),
        json.dumps({"alias": "m", "models": ["m%d" % i for i in range(45)]}).encode(),
        json.dumps({"alias": "m", "models": ["a" * 200]}).encode(),
        json.dumps({"alias": "m", "rpm_limit": 300, "tpm_limit": "1000"}).encode(),
        json.dumps({"alias": "m", "rpm_limit": True, "tpm_limit": 0}).encode(),
        json.dumps({"alias": "m", "rpm_limit": -5, "tpm_limit": 30.7}).encode(),
        json.dumps({"alias": "m", "rpm_limit": 1.9e9}).encode(),
    ]
    sent = []
    for raw in bodies:
        oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch, raw,
                                              "missing", GW_OK, gw)
        assert_pair(oracle, shell, oh, sh_hits)
        if gw is None:
            continue
        # one gateway call per case, identical method/path/bearer/bytes
        assert len(oh) == len(sh_hits) == 1, (oh, sh_hits)
        sent.append(json.loads(oh[0][3]))
    if gw is None:
        pytest.skip("a real gateway owns the port; the request-shape cases "
                    "below need the stub")
    # case 0: str() of every element, containers included (Python repr)
    assert sent[0]["models"] == ["x", "5", "{'k': 1}", "None", "True"]
    # cases 1-2: an empty list and a non-list both leave 'models' off entirely
    assert "models" not in sent[1] and "models" not in sent[2]
    # case 3: models[:40];  case 4: each name truncated to 128
    assert len(sent[3]["models"]) == 40 and sent[3]["models"][-1] == "m39"
    assert len(sent[4]["models"][0]) == 128
    # case 5: tpm_limit "1000" is a numeric STRING, so it is dropped; 300 stays
    assert sent[5]["rpm_limit"] == 300 and "tpm_limit" not in sent[5]
    # case 6: True is a bool and 0 is not > 0 — both dropped
    assert "rpm_limit" not in sent[6] and "tpm_limit" not in sent[6]
    # case 7: -5 dropped, 30.7 truncated by int() to 30
    assert "rpm_limit" not in sent[7] and sent[7]["tpm_limit"] == 30
    # case 8: 1.9e9 -> int() -> an integer, never 1900000000.0
    assert sent[8]["rpm_limit"] == 1900000000


# ---------------------------------------------------------------------------
# store states around the write
# ---------------------------------------------------------------------------

def test_mint_without_a_key_writes_nothing(tmp_path, monkeypatch, gw):
    plan = [(200, json.dumps({"key_info": {"token": HASH1}}).encode())]
    raw = json.dumps({"alias": "nokey"}).encode()
    oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch, raw, "one",
                                          plan, gw)
    assert_pair(oracle, shell, oh, sh_hits)
    if gw is None:
        pytest.skip("the scripted no-key answer needs the stub")
    assert json.loads(oracle["body"]) == {"success": True, "key": "",
                                          "token": HASH1, "pair_uri": "",
                                          "alias": "nokey", "models": ["*"]}
    assert oracle["pairs"] == PAIR_SEEDS["one"]


def test_mint_on_an_unwritable_pairing_store(tmp_path, monkeypatch, gw):
    for seed in ("garbage", "obj_not_dict"):
        oracle, shell, oh, sh_hits = run_pair(tmp_path, monkeypatch,
                                              json.dumps({"alias": "s"}).encode(),
                                              seed, GW_OK, gw)
        assert_pair(oracle, shell, oh, sh_hits)
    # A store directory that refuses writes: app.py's `except OSError: pass`
    # means the key is STILL minted and the answer is still a 200.
    raw = json.dumps({"alias": "ro"}).encode()
    o = OracleMint(tmp_path / "oracle2", monkeypatch, "missing")
    o.pin_master_key()
    o.pairs.parent.mkdir(parents=True, exist_ok=True)
    o.pairs.parent.chmod(0o500)
    try:
        oracle = o.post(KEY_ROUTE, raw)
    finally:
        o.pairs.parent.chmod(0o700)
    home = shell_home_mint(tmp_path / "shell2", "missing")
    (home / PAIR_REL).parent.mkdir(parents=True, exist_ok=True)
    (home / PAIR_REL).parent.chmod(0o500)
    be = BellBackend()
    sh = Shell(home, be.origin)
    try:
        shell = sh.post(KEY_ROUTE, raw)
        shell["pairs"], shell["mode"] = shell_snapshot(home)
        shell["relay_hits"] = []
    finally:
        (home / PAIR_REL).parent.chmod(0o700)
        sh.stop()
        be.close()
    assert_pair(oracle, shell, [], [])
