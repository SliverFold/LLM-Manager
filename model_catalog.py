"""Curated model download catalog for the vLLM and LM Studio installer cards.

Each entry is a model the user can download with one click:
  - vLLM: safetensors from a Hugging Face repo (served by `vllm serve`).
  - LM Studio: GGUF from a Hugging Face repo (loaded by `lms load`).

`repo` is the HF repo name. For LM Studio, `file` is the specific GGUF file
inside the repo (quantization) — it may be a glob (e.g. `Qwen3.8-Flash-Next-Q4_0*`
for a multi-part GGUF). For vLLM, `file` is optional (downloads the whole repo).
`size` is the approximate download size. `vram` is the VRAM the model fits in
(16/24/32 GB) — used to group the 16/24/32 GB versions of a model.
`family` is the picker group label (the searchable model picker groups by it).

All models are the newest releases (Amazon Ergo, Qwen 3.5 / 3.6 / 3.8 / 4,
Gemma 4, Inkling 2, MiniCPM5), aiming for the Q4 / 4-bit variants (AWQ-4bit /
INT4 / NVFP4 / MXFP4 for vLLM; Q4_K_M / Q4_0 for LM Studio). The Qwen3.8-27B
family has 16/24/32 GB versions. Sizes are the real repo/file weights (checked
on HF, Dec 2026).

Amazon Ergo (1.1T MoE, 55B active, Dec 2026) is the one catalog model that is
NOT a 4-bit-on-consumer-hardware model: its smallest lossless-ish form is
MXFP4 at 626 GB, so the GGUF entries go down to ~2-bit (IQ2_S / IQ2_XXS,
285-361 GB) for workstation rigs. llama.cpp needs a build with PR #33485
(merged); vLLM needs the Ergo image / nightly.
"""

# vLLM models (safetensors). The Qwen3.8-27B family has 16/24/32 GB versions.
VLLM_MODELS = [
    {'slug': 'ergo-1t-mxfp4',  'name': 'Amazon Ergo (1.1T MoE, MXFP4)',  'repo': 'Amazon-FMR/Ergo',        'size': '~626 GB', 'vram': None, 'family': 'Amazon Ergo'},
    {'slug': 'ergo-1t-mxfp8',  'name': 'Amazon Ergo (1.1T MoE, MXFP8)',  'repo': 'Amazon-FMR/Ergo-mxfp8',  'size': '~1.17 TB', 'vram': None, 'family': 'Amazon Ergo'},
    {'slug': 'ergo-1t-bf16',   'name': 'Amazon Ergo (1.1T MoE, BF16)',   'repo': 'Amazon-FMR/Ergo-bf16',   'size': '~2.22 TB', 'vram': None, 'family': 'Amazon Ergo'},
    {'slug': 'qwen4-35b-a3b-fp8',   'name': 'Qwen4 35B-A3B (MoE, FP8)',       'repo': 'Qwen/Qwen4-35B-A3B-FP8',        'size': '~60 GB',  'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen4-35b-a3b-nvfp4', 'name': 'Qwen4 35B-A3B (MoE, NVFP4)',     'repo': 'RadixArk/Qwen4-35B-A3B-NVFP4',  'size': '~47 GB',  'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen4-35b-a3b-w4a16',  'name': 'Qwen4 35B-A3B (MoE, W4A16 int4)', 'repo': 'Twu31/Qwen4-35B-A3B-INT4-W4A16-LowLatency', 'size': '~43 GB', 'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen4-35b-a3b-mxfp4',  'name': 'Qwen4 35B-A3B (MoE, MXFP4)',     'repo': 'intel-ai/Qwen4-35B-A3B-MXFP4-AutoRound', 'size': '~46 GB', 'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen4-35b-a3b',       'name': 'Qwen4 35B-A3B (MoE, BF16)',      'repo': 'Qwen/Qwen4-35B-A3B',            'size': '~114 GB', 'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen35-9b',        'name': 'Qwen3.5 9B (BF16)',            'repo': 'Qwen/Qwen3.5-9B',                'size': '~10 GB',  'vram': None, 'family': 'Qwen3.5'},
    {'slug': 'qwen35-27b',       'name': 'Qwen3.5 27B (AWQ 4-bit)', 'repo': 'cyankiwi/Qwen3.5-27B-AWQ-4bit',  'size': '~16 GB',  'vram': None, 'family': 'Qwen3.5'},
    {'slug': 'qwen38-27b-16',    'name': 'Qwen3.8 27B (16 GB, INT4)',   'repo': 'RedHatAI/Qwen3.8-27B-INT4',        'size': '~14 GB',  'vram': 16, 'family': 'Qwen3.8 27B'},
    {'slug': 'qwen38-27b-24',    'name': 'Qwen3.8 27B (24 GB, NVFP4)',   'repo': 'nvidia/Qwen3.8-27B-NVFP4-QAD',     'size': '~16 GB',  'vram': 24, 'family': 'Qwen3.8 27B'},
    {'slug': 'qwen38-27b-32',    'name': 'Qwen3.8 27B (32 GB, FP8)',   'repo': 'Qwen/Qwen3.8-27B-FP8',            'size': '~27 GB',  'vram': 32, 'family': 'Qwen3.8 27B'},
    {'slug': 'qwen38-flashnext', 'name': 'Qwen3.8 Flash-Next (MXFP4)', 'repo': 'amd/Qwen3.8-Flash-Next-Quark-MXFP4', 'size': '~20 GB', 'vram': None, 'family': 'Qwen3.8 Flash-Next'},
    {'slug': 'qwen35-35b-a3b',   'name': 'Qwen3.5 35B-A3B (MoE, AWQ 4-bit)', 'repo': 'cyankiwi/Qwen3.5-35B-A3B-AWQ-4bit', 'size': '~20 GB', 'vram': None, 'family': 'Qwen3.5-35B-A3B'},
    {'slug': 'qwen36-35b-a3b',   'name': 'Qwen3.6 35B-A3B (MoE, NVFP4)', 'repo': 'nvidia/Qwen3.6-35B-A3B-NVFP4',  'size': '~24 GB',  'vram': 24, 'family': 'Qwen3.6-35B-A3B'},
    {'slug': 'gemma4-12b',       'name': 'Gemma 4 12B (W4A16)',   'repo': 'google/gemma-4-12B-it-qat-w4a16-ct', 'size': '~8 GB',  'vram': None, 'family': 'Gemma 4'},
    {'slug': 'gemma4-26b-a4b',   'name': 'Gemma 4 26B-A4B (MoE, NVFP4)', 'repo': 'nvidia/Gemma-4-26B-A4B-NVFP4', 'size': '~16 GB',  'vram': None, 'family': 'Gemma 4'},
    {'slug': 'gemma4-31b',       'name': 'Gemma 4 31B (NVFP4)',   'repo': 'nvidia/Gemma-4-31B-IT-NVFP4',      'size': '~20 GB',  'vram': None, 'family': 'Gemma 4'},
    {'slug': 'inkling2-mini',    'name': 'Inkling 2 Mini (MoE, 20 GB)', 'repo': 'thinkingmachines/Inkling-2-Mini', 'size': '~20 GB', 'vram': 24, 'family': 'Inkling 2'},
    # Inkling 2 Small (Thinking Machines, 594B MoE / 17B active, multimodal,
    # Apache 2.0). Official weights are already NVFP4 (modelopt) — 393 GB.
    {'slug': 'inkling2-small-nvfp4', 'name': 'Inkling 2 Small (594B MoE, NVFP4)',  'repo': 'thinkingmachines/Inkling-2-Small',        'size': '~393 GB', 'vram': None, 'family': 'Inkling 2'},
    {'slug': 'inkling2-small-mxfp8', 'name': 'Inkling 2 Small (594B MoE, MXFP8)',  'repo': 'thinkingmachines/Inkling-2-Small-MXFP8',  'size': '~623 GB', 'vram': None, 'family': 'Inkling 2'},
    {'slug': 'minicpm5-2b',      'name': 'MiniCPM5 2B (BF16)',      'repo': 'openbmb/MiniCPM5-2B',             'size': '~5 GB',   'vram': 16, 'family': 'MiniCPM5'},
    {'slug': 'ive-4b',           'name': 'IVE-4B (BF16)',         'repo': 'illuin/IVE-4B',                  'size': '~4.5 GB', 'vram': None, 'family': 'IVE (illuin)'},
    {'slug': 'ivonnet-0.8b',     'name': 'Ivonnet-0.8B (BF16)',   'repo': 'illuin/Ivonnet-0.8B',            'size': '~0.9 GB', 'vram': None, 'family': 'Ivonnet (illuin)'},
    {'slug': 'gpt-oss-20b',      'name': 'GPT-OSS 20B (MXFP4)',   'repo': 'openai/gpt-oss-20b',            'size': '~16 GB',  'vram': 16, 'family': 'GPT-OSS'},
]

# LM Studio models (GGUF). The Qwen3.8-27B family has 16/24/32 GB versions.
LMSTUDIO_MODELS = [
    {'slug': 'ergo-mxfp4',        'name': 'Amazon Ergo (1.1T MoE, MXFP4)',        'repo': 'ggml-org/Ergo-GGUF',                    'file': 'Ergo-MXFP4*',           'size': '~622 GB',  'vram': None, 'family': 'Amazon Ergo'},
    {'slug': 'ergo-iq2s',         'name': 'Amazon Ergo (1.1T MoE, IQ2_S)',        'repo': 'Firworks/Ergo-IQ2_S-GGUF',              'file': 'Ergo-IQ2_S-*',          'size': '~361 GB',  'vram': None, 'family': 'Amazon Ergo'},
    {'slug': 'ergo-iq2xxs-1card', 'name': 'Amazon Ergo (1.1T MoE, IQ2_XXS 1-card)', 'repo': 'HumanjavaEnterprises/Ergo-upstream-GGUF', 'file': 'Ergo-IQ2_XXS-onecard*', 'size': '~285 GB',  'vram': None, 'family': 'Amazon Ergo'},
    {'slug': 'qwen4-35b-a3b-q4km',   'name': 'Qwen4 35B-A3B (MoE, Q4_K_M)',  'repo': 'bartowski/Qwen4-35B-A3B-GGUF', 'file': 'Qwen4-35B-A3B-Q4_K_M.gguf',  'size': '~37 GB',  'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen4-35b-a3b-iq4xs',  'name': 'Qwen4 35B-A3B (MoE, IQ4_XS)',  'repo': 'bartowski/Qwen4-35B-A3B-GGUF', 'file': 'Qwen4-35B-A3B-IQ4_XS.gguf',  'size': '~32 GB',  'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen4-35b-a3b-iq3xxs', 'name': 'Qwen4 35B-A3B (MoE, IQ3_XXS)', 'repo': 'bartowski/Qwen4-35B-A3B-GGUF', 'file': 'Qwen4-35B-A3B-IQ3_XXS.gguf', 'size': '~28 GB',  'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen4-35b-a3b-iq2xs',  'name': 'Qwen4 35B-A3B (MoE, IQ2_XS)',  'repo': 'bartowski/Qwen4-35B-A3B-GGUF', 'file': 'Qwen4-35B-A3B-IQ2_XS.gguf',  'size': '~24 GB',  'vram': None, 'family': 'Qwen4 35B-A3B'},
    {'slug': 'qwen35-9b',        'name': 'Qwen3.5 9B (Q4_K_M)',            'repo': 'unsloth/Qwen3.5-9B-GGUF',         'file': 'Qwen3.5-9B-Q4_K_M.gguf',         'size': '~5.5 GB',  'vram': None, 'family': 'Qwen3.5'},
    {'slug': 'qwen35-27b',       'name': 'Qwen3.5 27B (Q4_K_M)',           'repo': 'unsloth/Qwen3.5-27B-GGUF',        'file': 'Qwen3.5-27B-Q4_K_M.gguf',        'size': '~16 GB',   'vram': None, 'family': 'Qwen3.5'},
    {'slug': 'qwen38-27b-16',    'name': 'Qwen3.8 27B (16 GB, Q3_K_M)',   'repo': 'bartowski/Qwen3.8-27B-GGUF',      'file': 'Qwen3.8-27B-Q3_K_M.gguf',        'size': '~16 GB',   'vram': 16, 'family': 'Qwen3.8 27B'},
    {'slug': 'qwen38-27b-24',    'name': 'Qwen3.8 27B (24 GB, Q4_K_M)',   'repo': 'bartowski/Qwen3.8-27B-GGUF',      'file': 'Qwen3.8-27B-Q4_K_M.gguf',        'size': '~20 GB',   'vram': 24, 'family': 'Qwen3.8 27B'},
    {'slug': 'qwen38-27b-32',    'name': 'Qwen3.8 27B (32 GB, Q8_0)',   'repo': 'bartowski/Qwen3.8-27B-GGUF',      'file': 'Qwen3.8-27B-Q8_0.gguf',          'size': '~32 GB',   'vram': 32, 'family': 'Qwen3.8 27B'},
    {'slug': 'qwen38-flashnext', 'name': 'Qwen3.8 Flash-Next (Q4_0)',    'repo': 'bartowski/Qwen3.8-Flash-Next-GGUF', 'file': 'Qwen3.8-Flash-Next-Q4_0*',      'size': '~12 GB',   'vram': None, 'family': 'Qwen3.8 Flash-Next'},
    {'slug': 'qwen35-35b-a3b',   'name': 'Qwen3.5 35B-A3B (MoE, Q4_K_M)', 'repo': 'bartowski/Qwen_Qwen3.5-35B-A3B-GGUF', 'file': 'Qwen_Qwen3.5-35B-A3B-Q4_K_M.gguf',   'size': '~20 GB',   'vram': None, 'family': 'Qwen3.5-35B-A3B'},
    {'slug': 'qwen38-27b-uncensored', 'name': 'Qwen3.8 27B Uncensored (Q4_K_M)', 'repo': 'JonathanColetti/Qwen3.8-27B-Uncensored-GGUF', 'file': 'Qwen3.8-27B-Uncensored-Q4_K_M.gguf', 'size': '~17 GB', 'vram': 24, 'family': 'Qwen3.8 Uncensored'},
    {'slug': 'qwen38-neo-coder', 'name': 'Qwen3.8 NEO CODER MAX (Q4_K_M, MTP)', 'repo': 'DavidAU/Qwen3.8-27B-TURBO-Fable-Cold-Fusion-735-882-Heretic-Uncensored-NEO-CODER-MAX-MTP-GGUF', 'file': 'Qwen3.8-27B-TBrill-TurboFCFusion-735-882-Here-Uncen-NEO-CODER-MAX-MTP-Q4_K_M.gguf', 'size': '~18.5 GB', 'vram': 24, 'family': 'Qwen3.8 NEO'},
    {'slug': 'ternary-bonsai-27b', 'name': 'Ternary-Bonsai 2.5 27B (ternary Q2_0)', 'repo': 'prism-ml/Ternary-Bonsai-2.5-27B-GGUF', 'file': 'Ternary-Bonsai-2.5-27B-Q2_0.gguf', 'size': '~7.7 GB', 'vram': 16, 'family': 'Ternary-Bonsai'},
    {'slug': 'ornith-1.5-9b',    'name': 'Ornith 1.5 9B (Q4_K_M)',        'repo': 'ornith-ai/Ornith-1.5-9B-GGUF',    'file': 'Ornith-1.5-9B-Q4_K_M.gguf',       'size': '~5.8 GB',  'vram': 16, 'family': 'Ornith 1.5'},
    {'slug': 'lfm25-24b-a2b',    'name': 'LFM2.5 24B-A2B (MoE, Q4_K_M)', 'repo': 'AtomicChat/LFM2.5-24B-A2B-Uncensored-GGUF', 'file': 'LFM2.5-24B-A2B-Uncensored-AD-Q4_K_M.gguf', 'size': '~15 GB', 'vram': 16, 'family': 'LFM2.5-24B-A2B'},
    {'slug': 'gemma4-12b',       'name': 'Gemma 4 12B (Q4_0)',           'repo': 'google/gemma-4-12B-it-qat-q4_0-gguf', 'file': 'gemma-4-12b-it-qat-q4_0.gguf',  'size': '~8 GB',    'vram': None, 'family': 'Gemma 4'},
    {'slug': 'gemma4-26b-a4b',   'name': 'Gemma 4 26B-A4B (MoE, Q4_0)', 'repo': 'google/gemma-4-26B-A4B-it-qat-q4_0-gguf', 'file': 'gemma-4-26B_q4_0-it.gguf',  'size': '~16 GB',   'vram': None, 'family': 'Gemma 4'},
    {'slug': 'gemma4-31b',       'name': 'Gemma 4 31B (Q4_0)',           'repo': 'google/gemma-4-31B-it-qat-q4_0-gguf', 'file': 'gemma-4-31B_q4_0-it.gguf',     'size': '~20 GB',   'vram': None, 'family': 'Gemma 4'},
    {'slug': 'minicpm5-2b',      'name': 'MiniCPM5 2B (Q4_K_M)',         'repo': 'openbmb/MiniCPM5-2B-GGUF',        'file': 'MiniCPM5-2B-Q4_K_M.gguf',         'size': '~1.6 GB',  'vram': 16, 'family': 'MiniCPM5'},
    {'slug': 'inkling2-mini',    'name': 'Inkling 2 Mini (Q4_K_M)',      'repo': 'unsloth/Inkling-2-Mini-GGUF',     'file': 'Inkling-2-Mini-UD-Q4_K_M.gguf',   'size': '~17 GB',   'vram': None, 'family': 'Inkling 2'},
    # Inkling 2 Small GGUFs: sharded quants live in per-quant SUBDIRECTORIES
    # (unlike Ergo's flat shards), and the hf CLI's --include matches the full
    # repo path — so the globs carry a leading '*' to cross the dir.
    # Vision needs the mmproj-*.gguf sidecar from the same repo (not
    # auto-downloaded). Needs a recent llama.cpp.
    {'slug': 'inkling2-small-q4kxl', 'name': 'Inkling 2 Small (594B MoE, UD-Q4_K_XL)', 'repo': 'unsloth/Inkling-2-Small-GGUF',   'file': '*UD-Q4_K_XL-*.gguf',    'size': '~354 GB',  'vram': None, 'family': 'Inkling 2'},
    {'slug': 'inkling2-small-iq3xxs', 'name': 'Inkling 2 Small (594B MoE, UD-IQ3_XXS)', 'repo': 'unsloth/Inkling-2-Small-GGUF',  'file': '*UD-IQ3_XXS-*.gguf',    'size': '~226 GB',  'vram': None, 'family': 'Inkling 2'},
    {'slug': 'inkling2-small-iq2xxs', 'name': 'Inkling 2 Small (594B MoE, IQ2_XXS)',   'repo': 'bartowski/Inkling-2-Small-GGUF', 'file': '*Inkling-2-Small-IQ2_XXS-*.gguf', 'size': '~166 GB',  'vram': None, 'family': 'Inkling 2'},
    {'slug': 'ive-4b',           'name': 'IVE-4B (Q4_K_M)',             'repo': 'Hansda/IVE-4B-GGUF',              'file': 'IVE-4B-Q4_K_M.gguf',              'size': '~2.2 GB',  'vram': None, 'family': 'IVE (illuin)'},
    {'slug': 'ivonnet-0.8b',     'name': 'Ivonnet-0.8B (Q4_K_M)',        'repo': 'Hansda/Ivonnet-0.8B-GGUF',        'file': 'Ivonnet-0.8B-Q4_K_M.gguf',        'size': '~0.4 GB',  'vram': None, 'family': 'Ivonnet (illuin)'},
    {'slug': 'gpt-oss-20b',      'name': 'GPT-OSS 20B (Q4_K_M)',        'repo': 'unsloth/gpt-oss-20b-GGUF',       'file': 'gpt-oss-20b-Q4_K_M.gguf',         'size': '~11.6 GB', 'vram': 16, 'family': 'GPT-OSS'},
]
