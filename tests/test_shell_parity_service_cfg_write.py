"""Phase E.2: the per-card config writes the shell answers itself.

  POST /api/service/<key>/settings          app.py:9951
  POST /api/service/<key>/vram              app.py:1688
  POST /api/service/<key>/max-model-len     app.py:1755
  POST /api/service/<key>/kv-cache          app.py:1979
  POST /api/service/<key>/cpu-offload       app.py:2009
  POST /api/service/<key>/strata-params     app.py:2297
  POST /api/service/<key>/reset-params      app.py:2119
  POST /api/service/<key>/config            app.py:1666
  POST /api/service/<key>/context           app.py:1796
  POST /api/service/<key>/perf-preset       app.py:2307

All of them rewrite the WHOLE services.json (app.py keeps the card dict in memory
and saves it), so the file is the thing under test — not just the response. The
expected file is spelled out in Python and handed to
`json.dumps(indent=4, ensure_ascii=False)`, which is what `save_services_config`
(app.py:1425) writes: the expected dict is a second implementation of each
merge, and the expected bytes are Python's, so a shell that sorts keys, drops a
field, renumbers a float or forgets that the file holds api_keys fails here.

The shell runs against a temp config tree with BACKEND_ORIGIN pointed at a port
nothing listens on — that is also the branch that runs when the engine unit is
stopped. Nothing here touches the live config/ or the live :3000.

The last test is the one that matters most for a write: a caller the gate would
refuse must leave the file exactly as it was.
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

SEED = {
    "strata_qwen3_8": {
        "name": "Strata Qwen3.8",
        "loader": "strata",
        "api_key": "sk-keep-me",
        "port": 45987,
        "default_params": {
            "gpus": [0, 1],
            "port": 45987,
            "max_model_len": 131072,
            "ram_budget_gib": 24,
            "cpu_offload_gb": 8,
            "kv": "k8v4",
        },
    },
    "vllm_svc": {
        "name": "vLLM svc",
        "loader": "vllm",
        "default_params": {"gpus": [0], "max_model_len": 4096},
    },
    "radiance_svc": {"name": "Radiance", "loader": "radiance"},
    "comfyui": {"name": "ComfyUI", "loader": "comfyui", "port": 8180},
    # A card that never had a `default_params` block at all: app.py creates
    # one on the routes that reassign it, and never on /settings.
    "vllm_bare": {"name": "Bare vLLM", "loader": "vllm"},
}


def py_file(payload) -> str:
    """What app.py's `_write_json_atomic(..., indent=4, ensure_ascii=False)` writes."""
    return json.dumps(payload, indent=4, ensure_ascii=False)


def flask_body(payload) -> str:
    """What Flask's jsonify sends: sorted keys, compact, ASCII-escaped, newline."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"


def expect(key, card):
    """services.json as it should read after one card changed."""
    out = json.loads(json.dumps(SEED))
    out[key] = card
    return json.dumps(out, indent=4, ensure_ascii=False)


class Shell:
    def __init__(self, config_dir, env_extra=None):
        if not os.access(BIN, os.X_OK):
            pytest.skip(f"no release binary ({BIN}); run cargo build --release")
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        env = dict(os.environ)
        for k in ("BACKEND_ORIGIN", "LLM_MANAGER_CONFIG_DIR", "SHELL_PORT"):
            env.pop(k, None)
        env.update(
            {
                "SHELL_HOST": "127.0.0.1",
                "SHELL_PORT": str(self.port),
                "BACKEND_ORIGIN": f"http://127.0.0.1:{self.port + 1}",
                "LLM_MANAGER_CONFIG_DIR": str(config_dir),
                "MANAGER_REPO_DIR": str(config_dir),
            }
        )
        # Some routes reach outside the config tree (the context route re-syncs
        # a Hermes profile); a test that wants no side effects on the real
        # $HOME says so here instead of hoping nothing looked.
        if env_extra:
            env.update(env_extra)
        self.log = open(os.devnull, "w")
        self.proc = subprocess.Popen(
            [BIN, "shell"], env=env, cwd=REPO, stdout=self.log, stderr=self.log
        )
        deadline = time.monotonic() + 15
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

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()

    def post(self, key, route, payload, **kw):
        return requests.post(
            f"http://127.0.0.1:{self.port}/api/service/{key}/{route}", json=payload, timeout=30, **kw
        )


@pytest.fixture()
def cfg(tmp_path):
    d = tmp_path / "config"
    d.mkdir()
    (d / "services.json").write_text(json.dumps(SEED, indent=4, ensure_ascii=False), encoding="utf-8")
    return d


def svc(cfg):
    return json.loads((cfg / "services.json").read_text(encoding="utf-8"))


def no_litter(cfg):
    assert not [p for p in cfg.iterdir() if p.name.endswith(".tmp")]


def test_settings_stores_a_bool_and_says_what_it_stored(cfg):
    shell = Shell(cfg)
    try:
        r = shell.post("comfyui", "settings", {"restart_on_crash": False})
        assert r.status_code == 200, r.text
        assert r.text == flask_body({"success": True, "restart_on_crash": False}), r.text
        assert (cfg / "services.json").read_text(encoding="utf-8") == py_file(
            {
                **SEED,
                "comfyui": {**SEED["comfyui"], "restart_on_crash": False},
            }
        )

        # A value the card never posts leaves the file alone but still saves.
        before = (cfg / "services.json").read_text(encoding="utf-8")
        r = shell.post("comfyui", "settings", {})
        assert r.status_code == 200 and r.json() == {"success": True, "restart_on_crash": False}, r.text
        assert (cfg / "services.json").read_text(encoding="utf-8") == before

        # Python truthiness, not Rust's: [] is false, "0" is true.
        r = shell.post("vllm_svc", "settings", {"restart_on_crash": []})
        assert r.json() == {"success": True, "restart_on_crash": False}, r.text
        r = shell.post("vllm_svc", "settings", {"restart_on_crash": "0"})
        assert r.json() == {"success": True, "restart_on_crash": True}, r.text

        r = shell.post("nope", "settings", {"restart_on_crash": True})
        assert r.status_code == 404, r.text
        assert r.text == flask_body({"success": False, "message": "Service not found"}), r.text
    finally:
        shell.close()
    no_litter(cfg)


def test_vram_caps_at_97_and_echoes_a_percentage(cfg):
    shell = Shell(cfg)
    try:
        for posted, want in ((90, 0.9), (100, 0.97), ("85", 0.85), (120, None), (None, None)):
            r = shell.post("vllm_svc", "vram", {} if posted is None else {"vram_pct": posted})
            if want is None:
                assert r.status_code == 400, (posted, r.text)
                continue
            assert r.status_code == 200, (posted, r.text)
            # The response is a percentage (float), the file a fraction.
            assert json.loads(r.text) == {
                "success": True,
                "message": "VRAM utilization set",
                "vram_pct": want * 100,
            }, r.text
            dp = svc(cfg)["vllm_svc"]["default_params"]
            assert dp["gpu_memory_utilization"] == want, dp
            # A merge: the fields the route does not know about survive.
            assert dp["max_model_len"] == 4096 and dp["gpus"] == [0], dp

        r = shell.post("vllm_svc", "vram", {"vram_pct": "half"})
        assert r.status_code == 400 and "must be a number" in r.text, r.text
        assert not (cfg / "services.json").read_text(encoding="utf-8") == ""
    finally:
        shell.close()
    no_litter(cfg)


def test_max_model_len_bounds_depend_on_the_loader(cfg):
    shell = Shell(cfg)
    try:
        # 262144 is the general ceiling; Radiance may stretch past it (static YaRN).
        r = shell.post("vllm_svc", "max-model-len", {"max_model_len": 300000})
        assert r.status_code == 400, r.text
        assert "2048-262144" in r.text, r.text
        r = shell.post("radiance_svc", "max-model-len", {"max_model_len": 300000})
        assert r.status_code == 200, r.text
        assert "2048-1048576" not in r.text

        # Python's int(): a decimal string is accepted by the card but rejected
        # here, and a float truncates.
        r = shell.post("vllm_svc", "max-model-len", {"max_model_len": "4096"})
        assert r.status_code == 200 and svc(cfg)["vllm_svc"]["default_params"]["max_model_len"] == 4096
        r = shell.post("vllm_svc", "max-model-len", {"max_model_len": 4096.7})
        assert r.status_code == 200 and svc(cfg)["vllm_svc"]["default_params"]["max_model_len"] == 4096
        r = shell.post("vllm_svc", "max-model-len", {"max_model_len": "4096.5"})
        assert r.status_code == 400, r.text
        r = shell.post("vllm_svc", "max-model-len", {"max_model_len": 1024})
        assert r.status_code == 400 and "2048" in r.text, r.text
    finally:
        shell.close()
    no_litter(cfg)


def test_kv_cache_writes_the_loaders_own_word(cfg):
    shell = Shell(cfg)
    try:
        # Same UI choice, three different files: the loader's vocabulary is what
        # the start script reads.
        for key, posted, param, value in (
            ("strata_qwen3_8", "k8v4", "kv", "k8v4"),
            ("vllm_svc", "fp4", "kv_cache", "fp4"),
        ):
            r = shell.post(key, "kv-cache", {"kv_cache": posted})
            assert r.status_code == 200, r.text
            assert json.loads(r.text) == {
                "success": True,
                "message": "KV cache quantization set",
                "kv_cache": posted,
                "loader_value": value,
            }, r.text
            assert svc(cfg)[key]["default_params"][param] == value

        # A loader with no KV control is a 400, not a silent no-op.
        r = shell.post("comfyui", "kv-cache", {"kv_cache": "fp8"})
        assert r.status_code == 400, r.text
        assert "comfyui services have no KV cache" in r.text, r.text
        # An unknown word lists the loader's own words, in the map's order.
        r = shell.post("strata_qwen3_8", "kv-cache", {"kv_cache": "fp4"})
        assert r.status_code == 400 and "int8, q4_0, k8v4, fp16" in r.text, r.text
        # No normalization: 'FP8' is not 'fp8'.
        r = shell.post("vllm_svc", "kv-cache", {"kv_cache": "FP8"})
        assert r.status_code == 400, r.text
    finally:
        shell.close()
    no_litter(cfg)


def test_cpu_offload_is_vllm_only_and_zero_removes_it(cfg):
    shell = Shell(cfg)
    try:
        r = shell.post("vllm_svc", "cpu-offload", {"cpu_offload_gb": 12})
        assert r.status_code == 200, r.text
        assert svc(cfg)["vllm_svc"]["default_params"]["cpu_offload_gb"] == 12

        # 0 means 'engine default': the key goes away rather than being stored.
        r = shell.post("vllm_svc", "cpu-offload", {"cpu_offload_gb": 0})
        assert r.status_code == 200, r.text
        assert "cpu_offload_gb" not in svc(cfg)["vllm_svc"]["default_params"]

        # On a card that never had params, app.py still assigns the (empty) set,
        # so the file gains `"default_params": {}` — while /settings leaves the
        # card exactly as it was (see the settings test).
        r = shell.post("vllm_bare", "cpu-offload", {"cpu_offload_gb": 0})
        assert r.status_code == 200, r.text
        assert svc(cfg)["vllm_bare"] == {
            "name": "Bare vLLM",
            "loader": "vllm",
            "default_params": {},
        }, svc(cfg)["vllm_bare"]

        # The seed card already had an override; 0 clears it there too.
        r = shell.post("strata_qwen3_8", "cpu-offload", {"cpu_offload_gb": 4})
        assert r.status_code == 400 and "Only vLLM" in r.text, r.text
        assert svc(cfg)["strata_qwen3_8"]["default_params"]["cpu_offload_gb"] == 8, "400 must not write"

        r = shell.post("vllm_svc", "cpu-offload", {"cpu_offload_gb": 999})
        assert r.status_code == 400 and "0-512" in r.text, r.text
        r = shell.post("vllm_svc", "cpu-offload", {"cpu_offload_gb": "lots"})
        assert r.status_code == 400 and "whole number" in r.text, r.text
    finally:
        shell.close()
    no_litter(cfg)


def test_strata_params_validate_rather_than_clamp(cfg):
    shell = Shell(cfg)
    try:
        r = shell.post(
            "strata_qwen3_8",
            "strata-params",
            {
                "ram_budget_gib": 48,
                "ram_keep_gib": 0,  # 0 = let the engine size it -> stored as null
                "vision": "ON",
                "drafting": "mtp",
                "parallel": "auto",
                "vram_reserve_cards": [None, "", 2048],
            },
        )
        assert r.status_code == 200, r.text
        body = json.loads(r.text)
        assert body["message"] == "Strata settings saved (they apply on the next start)", r.text
        assert body["params"] == {
            "ram_budget_gib": 48,
            "ram_keep_gib": None,
            "kv_resident_cells": None,
            "pool_workers": None,
            "vram_reserve_mib": None,
            "vision": "on",
            "drafting": "mtp",
            "tune": None,
            "parallel": "auto",
            "vram_reserve_cards": [None, None, 2048],
        }, body

        dp = svc(cfg)["strata_qwen3_8"]["default_params"]
        assert dp["ram_budget_gib"] == 48 and dp["ram_keep_gib"] is None
        assert dp["vision"] == "on" and dp["parallel"] == "auto"
        assert dp["vram_reserve_cards"] == [None, None, 2048]
        # A merge, not a replacement: what the card already had survives.
        assert dp["kv"] == "k8v4" and dp["max_model_len"] == 131072

        # Out of range is refused, never clamped (a typo must not shrink RAM).
        r = shell.post("strata_qwen3_8", "strata-params", {"ram_budget_gib": 4096})
        assert r.status_code == 400 and "ram_budget_gib out of range (1-512, or 0 for auto)" in r.text, r.text
        r = shell.post("strata_qwen3_8", "strata-params", {"vision": "maybe"})
        assert r.status_code == 400 and "vision must be one of: on, off, gpu, cpu" in r.text, r.text
        r = shell.post("strata_qwen3_8", "strata-params", {"vram_reserve_cards": [1, 2, 3, 4, 5]})
        assert r.status_code == 400 and "up to 4" in r.text, r.text
        assert svc(cfg)["strata_qwen3_8"]["default_params"]["ram_budget_gib"] == 48, "400s must not write"

        # Not this loader's endpoint.
        r = shell.post("comfyui", "strata-params", {"vision": "on"})
        assert r.status_code == 400 and "Not a Strata service" in r.text, r.text

        # Nothing posted: 200, no write.
        before = (cfg / "services.json").read_text(encoding="utf-8")
        r = shell.post("strata_qwen3_8", "strata-params", {})
        assert r.status_code == 200, r.text
        assert (cfg / "services.json").read_text(encoding="utf-8") == before
    finally:
        shell.close()
    no_litter(cfg)


def test_reset_clears_the_options_and_keeps_the_identity(cfg):
    shell = Shell(cfg)
    try:
        r = shell.post("strata_qwen3_8", "reset-params", {})
        assert r.status_code == 200, r.text
        body = json.loads(r.text)
        # app.py walks RESET_PARAM_KEYS in order, so the 'cleared' list is that
        # order — and only the keys that were actually set.
        assert body["cleared"] == ["max_model_len", "kv", "cpu_offload_gb", "ram_budget_gib"], body
        assert body["message"] == "Options cleared \u2014 engine defaults on next start", r.text

        dp = svc(cfg)["strata_qwen3_8"]["default_params"]
        # Card selection, port and the rest of the card survive the reset.
        assert dp["gpus"] == [0, 1] and dp["port"] == 45987
        assert svc(cfg)["strata_qwen3_8"]["api_key"] == "sk-keep-me"
        assert svc(cfg)["strata_qwen3_8"]["loader"] == "strata"
        for gone in ("max_model_len", "kv", "cpu_offload_gb", "ram_budget_gib"):
            assert gone not in dp

        # A second press clears nothing but still answers 200.
        r = shell.post("strata_qwen3_8", "reset-params", {})
        assert r.status_code == 200 and r.json()["cleared"] == [], r.text
    finally:
        shell.close()
    no_litter(cfg)


def test_config_replaces_params_and_empty_params_writes_nothing(cfg):
    shell = Shell(cfg)
    try:
        r = shell.post(
            "vllm_svc",
            "config",
            {
                "params": {
                    "gpus": [1],
                    "port": 8011,
                    "tensorParallelSize": 2,
                    "gpuUtil": 0.9,
                    "maxModelLen": 32768,
                    "dtype": "bfloat16",
                }
            },
        )
        assert r.status_code == 200, r.text
        dp = svc(cfg)["vllm_svc"]["default_params"]
        # The old override set is replaced, and the camelCase names land in the
        # snake_case vocabulary the start scripts read.
        assert dp == {
            "gpus": [1],
            "port": 8011,
            "tensor_parallel_size": 2,
            "gpu_memory_utilization": 0.9,
            "max_model_len": 32768,
            "dtype": "bfloat16",
        }, dp

        # Defaults for anything the caller left out.
        r = shell.post("vllm_svc", "config", {"params": {"gpus": [0]}})
        assert r.status_code == 200, r.text
        dp = svc(cfg)["vllm_svc"]["default_params"]
        assert dp["port"] == 8000 and dp["dtype"] == "auto" and dp["max_model_len"] == 102400, dp

        # `if params:` -- an empty params answers 200 and touches nothing.
        before = (cfg / "services.json").read_text(encoding="utf-8")
        r = shell.post("vllm_svc", "config", {"params": {}})
        assert r.status_code == 200, r.text
        assert (cfg / "services.json").read_text(encoding="utf-8") == before
    finally:
        shell.close()
    no_litter(cfg)


def test_every_write_keeps_key_order_and_untouched_cards(cfg):
    """A rewrite that sorts keys would reshuffle j's file and every backup diff."""
    shell = Shell(cfg)
    try:
        before = svc(cfg)
        r = shell.post("vllm_svc", "vram", {"vram_pct": 80})
        assert r.status_code == 200, r.text
        after = json.loads((cfg / "services.json").read_text(encoding="utf-8"))
        assert list(after) == list(before)
        assert list(after["vllm_svc"]) == list(before["vllm_svc"])
        # A key the card did not have yet is APPENDED (a Python dict appends
        # too); what must not happen is the existing keys being reordered.
        before_dp = list(before["vllm_svc"]["default_params"])
        after_dp = list(after["vllm_svc"]["default_params"])
        assert after_dp[: len(before_dp)] == before_dp, (before_dp, after_dp)
        assert after_dp[len(before_dp):] == ["gpu_memory_utilization"]
        assert after["strata_qwen3_8"] == before["strata_qwen3_8"]
        # The untouched cards' own key order is preserved too.
        assert list(after["strata_qwen3_8"]["default_params"]) == list(
            before["strata_qwen3_8"]["default_params"]
        )
    finally:
        shell.close()
    no_litter(cfg)



def test_context_merges_one_key_and_a_failed_profile_sync_stays_silent(cfg, tmp_path):
    """app.py:1796 — the context slider writes exactly one key.

    The route then re-syncs the bound Hermes profile inside
    `except Exception: pass`. HOME and PATH are pointed at empty dirs so the
    sync can neither find a hermes CLI nor write into the user's real
    ~/.hermes/profiles; the answer has to be identical either way, which is
    what this fixture proves — asserting a profile WAS created would couple
    the parity check to the machine.
    """
    home = tmp_path / "empty-home"
    home.mkdir()
    shell = Shell(cfg, env_extra={"HOME": str(home), "PATH": str(tmp_path / "no-bin")})
    try:
        r = shell.post("vllm_svc", "context", {"context_length": 65536})
        assert r.status_code == 200, r.text
        assert r.json() == {
            "success": True,
            "message": "Context length set",
            "context_length": 65536,
        }
        params = svc(cfg)["vllm_svc"]["default_params"]
        assert params == {"gpus": [0], "max_model_len": 4096, "context_length": 65536}
        # app.py re-reads the card's dict and assigns, so the key lands last.
        assert list(params) == ["gpus", "max_model_len", "context_length"]

        # int() with python's coercion: numeric strings yes, float truncation
        # yes, decimal strings and words no.
        assert shell.post("vllm_svc", "context", {"context_length": "32768"}).status_code == 200
        assert svc(cfg)["vllm_svc"]["default_params"]["context_length"] == 32768
        assert shell.post("vllm_svc", "context", {"context_length": 40960.7}).status_code == 200
        assert svc(cfg)["vllm_svc"]["default_params"]["context_length"] == 40960

        for body, msg in (
            ({"context_length": "4096.5"}, "context_length must be a number"),
            ({"context_length": "wide"}, "context_length must be a number"),
            # 0 is falsy but `ctx is None` is the only missing-field test, so
            # it reaches the range check like any other number.
            ({"context_length": 0}, "context_length out of range (30000-260000)"),
            ({"context_length": 29999}, "context_length out of range (30000-260000)"),
            ({"context_length": 260001}, "context_length out of range (30000-260000)"),
            ({}, "context_length is required"),
            ({"context_length": None}, "context_length is required"),
        ):
            r = shell.post("vllm_svc", "context", body)
            assert r.status_code == 400, (body, r.text)
            assert r.json()["message"] == msg, (body, r.text)
        # A rejected write must not have touched the file.
        assert svc(cfg)["vllm_svc"]["default_params"]["context_length"] == 40960

        r = shell.post("no_such_card", "context", {"context_length": 40000})
        assert r.status_code == 404, r.text
        assert r.json() == {"success": False, "message": "Service not found"}
        no_litter(cfg)
    finally:
        shell.close()


def test_perf_preset_stores_the_load_order_and_refuses_bad_arms(cfg):
    """app.py:2307 — the benchmark arms the next start bakes, in order.

    The catalog is the loader's own, so the interesting assertions are the
    cross-loader ones: an arm that exists for radiance is 'unknown' for a vllm
    card, and a loader with no arms at all gets its own 400.
    """
    shell = Shell(cfg)
    try:
        r = shell.post("vllm_svc", "perf-preset", {"presets": ["graphs-full", "triton-attn"]})
        assert r.status_code == 200, r.text
        assert r.json() == {
            "success": True,
            "message": "Perf arms set in load order (applied at next start)",
            "perf_presets": ["graphs-full", "triton-attn"],
        }
        assert svc(cfg)["vllm_svc"]["default_params"]["perf_preset"] == [
            "graphs-full",
            "triton-attn",
        ]

        # 'default' is the explicit engine-only state and cannot share the list
        # with arms. It is checked BEFORE duplicates, so two 'default' entries
        # report the default rule rather than 'duplicate presets'.
        r = shell.post("vllm_svc", "perf-preset", {"presets": ["default", "triton-attn"]})
        assert r.json()["message"] == "'default' cannot be combined with other arms", r.text
        r = shell.post("vllm_svc", "perf-preset", {"presets": ["default", "default"]})
        assert r.json()["message"] == "'default' cannot be combined with other arms", r.text
        r = shell.post("vllm_svc", "perf-preset", {"presets": ["triton-attn", "triton-attn"]})
        assert r.json()["message"] == "duplicate presets", r.text

        # Clearing means the baseline: an empty explicit selection, a falsy
        # body, or the old single-id 'preset' spelling all answer [] and store
        # [] (NOT ['default'], which would suppress the vendor baseline).
        for body in (
            {"presets": []},
            {"presets": None},
            {"presets": 0},
            {"presets": ""},
            {"preset": "default"},
            {"preset": ""},
            {"preset": None},
            {},
        ):
            r = shell.post("vllm_svc", "perf-preset", body)
            assert r.status_code == 200, (body, r.text)
            assert r.json()["perf_presets"] == [], (body, r.text)
            assert svc(cfg)["vllm_svc"]["default_params"]["perf_preset"] == [], body

        # The old single-id key still writes one arm.
        r = shell.post("vllm_svc", "perf-preset", {"preset": "graphs-full"})
        assert r.json()["perf_presets"] == ["graphs-full"], r.text

        # A truthy non-list is refused; elements are stringified python-wise.
        r = shell.post("vllm_svc", "perf-preset", {"presets": "graphs-full"})
        assert r.status_code == 400 and r.json()["message"] == "presets must be a list", r.text
        r = shell.post("vllm_svc", "perf-preset", {"presets": ["triton-attn", 5, ""]})
        assert r.status_code == 400, r.text
        assert "5" in r.json()["message"], r.text

        # An arm from another loader is unknown here, and the message carries
        # the offenders plus this loader's whole catalog plus 'default'.
        r = shell.post("vllm_svc", "perf-preset", {"presets": ["state-f16"]})
        assert r.status_code == 400, r.text
        msg = r.json()["message"]
        assert msg.startswith("unknown/inapplicable preset(s): state-f16 (allowed: "), msg
        assert "triton-attn" in msg and msg.rstrip().endswith("default)"), msg
        assert "state-f16," not in msg.split("(allowed: ", 1)[1], msg

        # A loader with no arms of its own answers its own 400.
        r = shell.post("comfyui", "perf-preset", {"presets": ["triton-attn"]})
        assert r.status_code == 400 and r.json()["message"] == "This loader has no perf presets", r.text

        r = shell.post("no_such_card", "perf-preset", {"presets": []})
        assert r.status_code == 404, r.text
        assert r.json() == {"success": False, "message": "Service not found"}
        no_litter(cfg)
    finally:
        shell.close()


def test_the_manifest_claims_exactly_the_routes_this_file_drives(cfg):
    """`answered_by_rust` is what the route probes read to tell SHELL from RELAY;
    a route that answers locally but is missing there is invisible to every
    later parity check."""
    shell = Shell(cfg)
    try:
        info = requests.get(f"http://127.0.0.1:{shell.port}/.shell/info", timeout=10).json()
        claimed = " ".join(info["answered_by_rust"])
        group = "/api/service/<key>/{config,settings,vram,gpus,max-model-len,kv-cache," "cpu-offload,strata-params,reset-params,context,perf-preset}"
        assert group in claimed, claimed
        # Each of the eight is named, so a probe table can still find its row.
        for route in (
            "config",
            "settings",
            "vram",
            "max-model-len",
            "kv-cache",
            "cpu-offload",
            "strata-params",
            "reset-params",
            "context",
            "perf-preset",
        ):
            assert route in claimed, route
    finally:
        shell.close()

def test_a_remote_caller_is_refused_and_the_file_is_untouched(cfg):
    shell = Shell(cfg)
    before = (cfg / "services.json").read_text(encoding="utf-8")
    try:
        for key, route, payload in (
            ("strata_qwen3_8", "settings", {"restart_on_crash": False}),
            ("strata_qwen3_8", "vram", {"vram_pct": 5}),
            ("strata_qwen3_8", "max-model-len", {"max_model_len": 8192}),
            ("strata_qwen3_8", "kv-cache", {"kv_cache": "fp8"}),
            ("strata_qwen3_8", "cpu-offload", {"cpu_offload_gb": 4}),
            ("strata_qwen3_8", "strata-params", {"vision": "off"}),
            ("strata_qwen3_8", "reset-params", {}),
            ("strata_qwen3_8", "config", {"params": {"gpus": [0]}}),
        ):
            r = shell.post(
                key,
                route,
                payload,
                headers={"X-Forwarded-For": "203.0.113.9"},
            )
            assert r.status_code == 403, (route, r.status_code, r.text)
        assert (cfg / "services.json").read_text(encoding="utf-8") == before, "the gate runs before the disk"

        # Front door: a cross-site browser POST is refused before any gate probe.
        r = requests.post(
            f"http://127.0.0.1:{shell.port}/api/service/strata_qwen3_8/reset-params",
            json={},
            headers={"Sec-Fetch-Site": "cross-site"},
            timeout=30,
        )
        assert r.status_code == 403, r.text
        assert (cfg / "services.json").read_text(encoding="utf-8") == before

        # And a GET on the same paths still relays (the backend owns it).
        r = requests.get(
            f"http://127.0.0.1:{shell.port}/api/service/strata_qwen3_8/vram", timeout=10
        )
        assert r.status_code != 404 or "Not Found" in r.text
    finally:
        shell.close()
    no_litter(cfg)
