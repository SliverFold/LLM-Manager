"""The big-MoE releases (DeepSeek V4.1, Mistral 5 Flash, Nemotron Cascade 3)
stay in the catalog with one row per quant rung their repo publishes.

These are the models the Manager used to leave out because no single card holds
them: DeepSeek V4.1 Flash's cheapest rung is 507 GB, Mistral 5 Flash's 4-bit is
233 GB. Users with multi-GPU or host-RAM rigs asked for them, so the rule is now
"label the row with the repo's measured bytes, leave vram unset, and let the user
decide" — never "drop the model because this machine is too small".

The derived media rails (installer._expand_media_from_catalog) still cap by size
and skip sharded globs, which is correct for the small self-contained backends.
This test pins where the line actually sits so a future edit cannot silently
delete the big rows OR quietly start gating the small ones by hardware.
"""
import re

import model_catalog as mc

GGUF_RAILS = ("koboldcpp", "llamafile", "localai")
SAFETENSORS_RAILS = ("sglang", "tensorrt")

# Families added for the December 2026 wave, and the rungs each must carry.
LADDERS = {
    "DeepSeek V4.1": {"gguf": 4, "vllm": 1},
    "Mistral 5": {"gguf": 2, "vllm": 1},
}


def _rows(family):
    return [m for m in mc.LMSTUDIO_MODELS if m["family"] == family]


def _vllm_rows(family):
    return [m for m in mc.VLLM_MODELS if m["family"] == family]


def _size_gb(row):
    m = re.search(r"([\d.]+)\s*(TB|GB)", row.get("size") or "")
    if not m:
        return None
    return float(m.group(1)) * (1000 if m.group(2) == "TB" else 1)


def _media(slug):
    import installer
    return set(installer.MEDIA_MODELS.get(slug, {}))


def _cat_slug(row):
    return "cat-" + str(row["slug"]).lower().replace(" ", "-")


def test_each_release_carries_a_quant_ladder():
    """A big model is not one row: its repo publishes several quants and each
    one is a different machine's answer, so all of them belong in the list."""
    for family, want in LADDERS.items():
        gguf, vllm = _rows(family), _vllm_rows(family)
        assert len(gguf) >= want["gguf"], f"{family}: {len(gguf)} GGUF rows, want {want['gguf']}"
        assert len(vllm) >= want["vllm"], f"{family}: {len(vllm)} safetensors rows, want {want['vllm']}"
        rungs = sorted(_size_gb(r) for r in gguf if _size_gb(r))
        assert len(set(rungs)) >= 2, f"{family}: GGUF rungs are not a ladder: {rungs}"


def test_big_rows_are_reachable_on_the_engine_cards():
    """The llama.cpp / vLLM cards list these directly, so the rows must be
    well-formed downloads: a glob for sharded repos, no file key for HF folders."""
    for family in LADDERS:
        for row in _rows(family):
            assert row.get("file"), f"{row['slug']} has no file/glob"
            if (_size_gb(row) or 0) > 64:
                assert not row.get("vram"), (
                    f"{row['slug']} claims a {row['vram']} GB card at {row['size']}")
        for row in _vllm_rows(family):
            assert not row.get("file"), f"{row['slug']} lists a file, not a repo"


def test_small_siblings_still_reach_the_media_cards():
    """Nemotron Cascade 3 is a 3B-active MoE that fits a normal card, so its
    4-bit rungs must appear on the GGUF rails — a size gate may never quietly
    start hiding models that DO fit."""
    for row in _rows("NVIDIA Nemotron"):
        gb = _size_gb(row)
        if gb is None or gb > 40 or "*" in (row.get("file") or ""):
            continue
        for backend in GGUF_RAILS:
            assert _cat_slug(row) in _media(backend), (
                f"{row['slug']} ({row['size']}) missing from the {backend} card")
    for row in _vllm_rows("NVIDIA Nemotron"):
        gb = _size_gb(row)
        if gb is None or gb > 64:
            continue
        for backend in SAFETENSORS_RAILS:
            assert _cat_slug(row) in _media(backend), (
                f"{row['slug']} ({row['size']}) missing from the {backend} card")


def test_ladder_sizes_are_ordered_and_labelled():
    """Sizes must descend with the rung name so the card reads as a ladder, and
    no row may carry a blank size label — the size is the whole point of the row."""
    for family in LADDERS:
        rows = _rows(family)
        assert all(r.get("size") for r in rows), f"{family}: a row has no size label"
        q4 = [r for r in rows if "Q4_K_XL" in (r.get("file") or "").upper()]
        q_low = [r for r in rows if "IQ1" in (r.get("file") or "").upper()]
        if q4 and q_low:
            assert _size_gb(q4[0]) > _size_gb(q_low[0]), (
                f"{family}: Q4 rung is not bigger than the low-bit rung")
