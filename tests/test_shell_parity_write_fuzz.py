"""Bug hunt: malformed-body fuzz across every shell-native write route.

Oracle = the CURRENT app.py handlers through app.test_client(); shell =
the release binary with a dead backend. Both point at parallel config
trees; every payload must produce the same status AND the same raw
response bytes — including the global errorhandler's JSON envelope when
Python raises AttributeError on a truthy non-object body (flask
`data.get` on a list) or on `(non_str).strip()`.

Not fuzzed here: /api/settings (its own isinstance guard, already
pinned byte-exact by test_shell_parity_settings_write.py).

Run: .venv/bin/python -m pytest tests/test_shell_parity_write_fuzz.py
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

requests = pytest.importorskip("requests")

from test_shell_parity_phase_e6 import Shell  # noqa: E402


CASES = {
    "/api/card-order": [
        b"{}",
        b"[1]",
        b'[{"a":1}]',
        b"[]",
        b'"hi"',
        b"true",
        b"null",
        b"nope",
        b'{"left":["comfy","comfy","evil"],"right":[1,"totals"]}',
        b'{"left":"comfy"}',
    ],
    "/api/chat-order": [
        b"{}",
        b"[1]",
        b'"x"',
        b"[]",
        b'{"order":"abc"}',
        b'{"order":[1,"chat_a","chat_a","comfyui","zzz"]}',
        b'{"order":null}',
        b"nope",
    ],
    "/api/models/map/ignore": [
        b"{}",
        b'{"path":5}',
        b'{"path":["/x"]}',
        b'{"path":"relative"}',
        b'{"path":"  "}',
        b'{"path":null}',
        b'{"path":"/ok"}',
        b"[1]",
        b'"s"',
    ],
    "/api/models/scan-roots": [
        b"{}",
        b'{"auto":"no"}',
        b'{"auto":[]}',
        b'{"path":"/mnt/x"}',
        b'{"path":5}',
        b"[1]",
        b'["auto"]',
        b'"auto x"',
        b'"s"',
        b"true",
        b"null",
        b"nope",
    ],
    "/api/alerts": [
        b"{}",
        b"[1]",
        b'["log_errors"]',
        b'"enable the enabled flag"',
        b'"s"',
        b"true",
        b'{"enabled":"no"}',
        b'{"webhook_url":5}',
        b'{"webhook_url":null}',
        b'{"webhook_url":" HTTPS://hooks.x "}',
        b'{"webhook_url":"ftp://x"}',
        b'{"disk_min_gb":"12"}',
        b'{"disk_min_gb":[1]}',
        # NOT here: test-sends and clear_history are DELEGATED to the
        # backend by design (alert history/webhook state lives there), so
        # against a dead fixture backend the shell answers its relay text,
        # not the oracle's reply. E.6 pins the relay path itself.
    ],
    # The param family (service_cfg): 404 check first, then data.get on a
    # truthy non-dict body crashes Python. reset-params never reads the
    # body at all — [1] must edit, not crash, there.
    "/api/service/chat_a/vram": [
        b"[1]",
        b'"vram_pct"',
        b"12",
        b"true",
        b"null",
        b"[]",
        b'{"vram_pct":"abc"}',
        b'{"vram_pct":90}',
        b'{"vram_pct":150}',
    ],
    "/api/service/chat_a/gpus": [
        b"[1]",
        b'"gpus"',
        b"true",
        b'{"gpus":[1,"x"]}',
        b'{"gpus":[]}',
        b'{"gpus":[3,3,2]}',
        b'{"gpus":[3,3,2],"tp":"5"}',
    ],
    "/api/service/chat_a/reset-params": [b"[1]", b'"x"', b"null"],
    "/api/service/chat_a/config": [
        b"[1]",
        b'"params"',
        b"true",
        b'{"params":null}',
    ],
}

TRACKED = ["card_order.json", "chat_order.json", "model-ignore.json",
           "alerts.json", "platform.json"]


def _read(p):
    try:
        return open(p, "rb").read()
    except OSError:
        return None


def test_write_routes_malformed_bodies_parity(tmp_path):
    import app as appmod
    import loaders.base as lbase
    from _pytest.monkeypatch import MonkeyPatch

    cfgs, cfgb = tmp_path / "sh", tmp_path / "be"
    cfgs.mkdir(); cfgb.mkdir()
    # the shell validates chat keys against services.json on disk; give it
    # the same view the oracle gets in memory
    import json as _json
    (cfgs / "services.json").write_text(_json.dumps({"chat_a": {"name": "A"}}))
    sh = Shell(cfgs)

    mp = MonkeyPatch()
    try:
        mp.setattr(appmod, "SERVICES", {"chat_a": {"name": "A"}})
        mp.setattr(appmod, "CHAT_ORDER_FILE", cfgb / "chat_order.json")
        mp.setattr(appmod, "CARD_ORDER_FILE", cfgb / "card_order.json")
        mp.setattr(appmod, "ALERTS_FILE", cfgb / "alerts.json")
        mp.setattr(appmod, "MODEL_IGNORE_FILE", cfgb / "model-ignore.json")
        mp.setattr(lbase, "PLATFORM_CONFIG_FILE", str(cfgb / "platform.json"))
        mp.setattr(lbase, "discovered_drive_roots", lambda: [])

        mismatches = []
        for path, payloads in CASES.items():
            for body in payloads:
                o = appmod.app.test_client().post(
                    path, data=body, content_type="application/json")
                s = requests.post(f"http://127.0.0.1:{sh.port}{path}",
                                  data=body,
                                  headers={"Content-Type": "application/json"},
                                  timeout=10)
                if (o.status_code, o.get_data()) != (s.status_code, s.content):
                    mismatches.append((path, body, o.status_code,
                                       o.get_data(), s.status_code, s.content))
                # the config trees must not drift either
                drifted = False
                for name in TRACKED:
                    fa, fb = _read(cfgs / name), _read(cfgb / name)
                    if fa != fb:
                        mismatches.append((path, body, "shell FILE " + name,
                                           fa, "oracle FILE " + name, fb))
                        drifted = True
                if drifted:
                    for name in TRACKED:
                        for d in (cfgs, cfgb):
                            p = d / name
                            if p.exists():
                                p.unlink()
        sh.kill()
        sh = None

        if mismatches:
            report = "\n".join(
                f"{p} body={b!r}\n  oracle {a}: {ra!r}\n  shell  {c}: {rb!r}"
                for p, b, a, ra, c, rb in mismatches)
            pytest.fail(f"{len(mismatches)} oracle/shell divergences:\n{report}")
    finally:
        if sh is not None:
            sh.kill()
        mp.undo()
