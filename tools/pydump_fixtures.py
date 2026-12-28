"""Python fixtures for the shell's py_dump (json.dump indent=4, ensure_ascii=False)."""
import json

cases = {
    "card_order_two_cols": {"left": ["comfy", "backend", "system"], "right": ["totals", "benchmark"]},
    "card_order_empty": {"left": [], "right": []},
    "card_order_one": {"left": ["media"], "right": []},
    "chat_order_keys": ["strata_qwen3_8", "comfyui", "radiance", "backend-media", "paiton-x.1"],
    "chat_order_empty": [],
    "unicode_key": ["café-média", "日本語-svc"],
    "escapes": ['a"b', "a\\b", "a\nb", "a\tb", "a\x08b\x0cb"],
    "nested_scalars": {"left": [], "right": [], "note": None, "n": 3, "f": 1.5, "t": True},
}
out = {}
for name, obj in cases.items():
    out[name] = json.dumps(obj, indent=4, ensure_ascii=False)
print(json.dumps(out, indent=2))
