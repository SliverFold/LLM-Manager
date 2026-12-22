"""Gemma 4 reaches every backend card that can serve its file type.

The Manager hand-writes two model lists (vLLM safetensors, llama.cpp GGUF) and
**derives** the media-backend lists from them by file type, so a new model should
never need a third list. That derivation is also where a model can quietly
disappear: the GGUF rails cap by size, and a hand-maintained rail would simply
stop carrying the family. This test pins both halves — the rails carry every
Gemma 4 row of the right type, and the size/vram labels stay honest about which
card a row actually fits.

It also pins the 31B ladder: one entry per card size (16/24/32/48 GB). The
original 31B row claimed '~20 GB' on a repo whose payload is 32.6 GB, which is
exactly the mistake this guard makes expensive to repeat.
"""
import re

import model_catalog as mc

GGUF_RAILS = ("koboldcpp", "llamafile", "localai")
SAFETENSORS_RAILS = ("sglang", "tensorrt")


def _rows(family):
    return [m for m in mc.LMSTUDIO_MODELS if m["family"] == family]


def _vllm_rows(family):
    return [m for m in mc.VLLM_MODELS if m["family"] == family]


def _size_gb(row):
    m = re.search(r"([\d.]+)\s*GB", row.get("size") or "")
    return float(m.group(1)) if m else None


def _media(slug):
    import installer
    return set(installer.MEDIA_MODELS.get(slug, {}))


def _cat_slug(row):
    """How the derived rails key a catalog row (installer._expand_media_from_catalog)."""
    return "cat-" + str(row["slug"]).lower().replace(" ", "-")


def test_every_gemma4_gguf_reaches_every_gguf_card():
    for row in _rows("Gemma 4"):
        assert row["file"], f"{row['slug']} is in the GGUF list with no file"
        for backend in GGUF_RAILS:
            assert _cat_slug(row) in _media(backend), (
                f"{row['slug']} ({row['size']}) missing from the {backend} card")


def test_every_gemma4_safetensors_reaches_every_safetensors_card():
    for row in _vllm_rows("Gemma 4"):
        assert not row.get("file"), f"{row['slug']} is in the vLLM list with a GGUF file"
        for backend in SAFETENSORS_RAILS:
            assert _cat_slug(row) in _media(backend), (
                f"{row['slug']} ({row['size']}) missing from the {backend} card")


def test_big_gemma4_covers_each_card_size():
    """The 31B has one row per card it fits, so a 16 GB box is not handed a
    17.7 GB download and a two-card rig is not stuck at 4-bit."""
    sizes = {r["vram"] for r in _rows("Gemma 4") if r["slug"].startswith("gemma4-31b")}
    assert {16, 24, 32, 48} <= sizes, f"31B vram ladder is {sorted(sizes)}"


def test_size_label_fits_the_vram_class_it_claims():
    """No row may claim a payload bigger than the card class it advertises
    (10% of headroom for the tokenizer/metadata a GGUF carries)."""
    offenders = []
    for kind, rows in (("vllm", mc.VLLM_MODELS), ("llmstudio", mc.LMSTUDIO_MODELS)):
        for row in rows:
            gb, vram = _size_gb(row), row.get("vram")
            if gb and vram and gb > vram * 1.10:
                offenders.append(f"{kind}/{row['slug']} {row['size']} on a {vram} GB card")
    assert not offenders, "size label and vram class disagree: " + "; ".join(offenders)
