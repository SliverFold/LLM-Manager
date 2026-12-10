"""Model Map store-reference -> physical-file matcher.

Regression (2026-12-09): Strata's catalog entry for the *un-downloaded*
IQ3_XXS pack claimed the IQ3_S file off disk — the tokenizer split
'IQ3_S' into {iq3,s} and 'IQ3_XXS' into {iq3,xxs}, so the quant guard
('iq3' == 'iq3') passed. The map then showed a bogus 'IQ3_XXS' managed
row AND an orphan file row for the same 78 GB, inflating totals ~2x for
that model. Quants now merge into one token (iq3s / iq3xxs / q4km).
"""
import os

import app as A

REAL_FILE = {
    'name': 'Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S.gguf',
    'path': '/home/j/Documents/Strata/Models/IQ3_S/'
            'Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf',
    'size_gb': 77.88,
}


def _disk():
    return [dict(REAL_FILE)]


def test_quant_tokens_merge():
    assert 'iq3s' in A._mm_toks('IQ3_S')
    assert 'iq3xxs' in A._mm_toks('IQ3_XXS')
    assert 'q4km' in A._mm_toks('Q4_K_M')
    assert 'q4kxl' in A._mm_toks('UD-Q4_K_XL (Unsloth)')
    # merging must not swallow plain words
    assert 'flash' in A._mm_toks('Qwen3.8-Flash-Next IQ3_S')


def test_exact_variant_claims_the_file():
    cand = A._mm_match('Qwen3.8-Flash-Next IQ3_S',
                       'Qwen3.8-Flash-Next IQ3_S', _disk())
    assert cand is not None and cand['path'] == REAL_FILE['path']


def test_wrong_quant_variants_never_claim():
    for name in ('Qwen3.8-Flash-Next IQ3_XXS',
                 'Qwen3.8-Flash-Next Q2_0',
                 'Qwen3.8-Flash-Next UD-IQ3_XXS (Unsloth)',
                 'Qwen3.8-Flash-Next Q8_0 (Unsloth)'):
        assert A._mm_match(name, name, _disk()) is None, \
            f'{name} must not claim the IQ3_S file'


def test_wrong_row_no_longer_steals_when_ordered_first():
    """The live failure order: the catalog lists IQ3_XXS before IQ3_S."""
    disk = _disk()
    assert A._mm_match('Qwen3.8-Flash-Next IQ3_XXS',
                       'Qwen3.8-Flash-Next IQ3_XXS', disk) is None
    cand = A._mm_match('Qwen3.8-Flash-Next IQ3_S',
                       'Qwen3.8-Flash-Next IQ3_S', disk)
    assert cand is not None


def test_different_model_never_claims():
    for name in ('Inkling-2-Mini GSQ-RCO IQ3_S', 'Swift 1.5 IQ3_S'):
        assert A._mm_match(name, name, _disk()) is None, \
            f'{name} must not claim a Qwen3.8-Flash-Next file'


def test_mmproj_never_claimed_by_weight_refs():
    disk = [{'name': 'mmproj-Qwen3.8-Flash-Next-BF16.gguf',
             'path': '/home/j/Documents/Strata/Models/'
                     'mmproj-Qwen3.8-Flash-Next-BF16.gguf',
             'size_gb': 0.85}]
    assert A._mm_match('Qwen3.8-Flash-Next BF16',
                       'Qwen3.8-Flash-Next BF16', disk) is None


def test_route_uses_the_shared_matcher():
    """The inline A-D ladder was extracted so it can be tested at all."""
    with open(os.path.join(os.path.dirname(A.__file__), 'app.py'), encoding='utf-8') as f:
        src = f.read()
    assert "cand = _mm_match(ref, m['name'], disk, is_svc)" in src
    assert 'def _mm_match(' in src
