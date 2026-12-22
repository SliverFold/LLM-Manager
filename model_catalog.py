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
Gemma 4, Inkling 2, MiniCPM5, Meta Muse Glimmer, NVIDIA Nemotron 3 / 3.5,
Mistral 5 / Small 4 / Ministral 3), aiming for the Q4 / 4-bit variants (AWQ-4bit /
INT4 / NVFP4 / MXFP4 for vLLM; Q4_K_M / Q4_0 for LM Studio). The Qwen3.8-27B
family has 16/24/32 GB versions. Sizes are the real repo/file weights (checked
on HF, Dec 2026).

Amazon Ergo (1.1T MoE, 55B active, Dec 2026) is the one catalog model that is
NOT a 4-bit-on-consumer-hardware model: its smallest lossless-ish form is
MXFP4 at 626 GB, so the GGUF entries go down to ~2-bit (IQ2_S / IQ2_XXS,
285-361 GB) for workstation rigs. llama.cpp needs a build with PR #33485
(merged); vLLM needs the Ergo image / nightly.

Meta Muse Glimmer 1.5 (30B dense multimodal, Dec 2026) is the other end of that
curve: 30B for ~16 GB of 4-bit weights, so it is the default pick on a 16/24 GB
card. The newest archs — Muse Glimmer, Mistral 5 (NemoChonk), Nemotron 3.5 —
need a CURRENT llama.cpp / LM Studio build; an engine older than the release
refuses the file. Mistral's own repos are gated (accept the licence on HF), so
the Mistral GGUF entries point at unsloth's ungated quants, and the ~100B ones
(NemoChonk 95B-A7B, Mistral Small 4 119B) only fit a multi-card rig at 4-bit —
their single-card entries are Unsloth's dynamic low-bit quants, labelled as such.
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
    # Gemma 4 (Oct/Nov 2026): E2B/E4B any-to-any, 12B dense, 26B-A4B MoE, 31B
    # dense. Sizes below are the real safetensors bytes from the HF tree API.
    # Note the 31B NVFP4 repo ships ~1 byte/param (33 GB), so the Google W4A16
    # QAT checkpoint is the single-card form of that one.
    {'slug': 'gemma4-e4b-w4a16', 'name': 'Gemma 4 E4B (any-to-any, W4A16)', 'repo': 'google/gemma-4-E4B-it-qat-w4a16-ct', 'size': '~12 GB', 'vram': 16, 'family': 'Gemma 4'},
    {'slug': 'gemma4-12b',       'name': 'Gemma 4 12B (W4A16)',   'repo': 'google/gemma-4-12B-it-qat-w4a16-ct', 'size': '~10 GB',  'vram': 16, 'family': 'Gemma 4'},
    {'slug': 'gemma4-26b-a4b',   'name': 'Gemma 4 26B-A4B (MoE, NVFP4)', 'repo': 'nvidia/Gemma-4-26B-A4B-NVFP4', 'size': '~19 GB',  'vram': 24, 'family': 'Gemma 4'},
    {'slug': 'gemma4-31b-w4a16', 'name': 'Gemma 4 31B (W4A16)',   'repo': 'google/gemma-4-31B-it-qat-w4a16-ct', 'size': '~23 GB',  'vram': 32, 'family': 'Gemma 4'},
    {'slug': 'gemma4-31b',       'name': 'Gemma 4 31B (NVFP4)',   'repo': 'nvidia/Gemma-4-31B-IT-NVFP4',      'size': '~33 GB',  'vram': None, 'family': 'Gemma 4'},
    {'slug': 'inkling2-mini',    'name': 'Inkling 2 Mini (MoE, 20 GB)', 'repo': 'thinkingmachines/Inkling-2-Mini', 'size': '~20 GB', 'vram': 24, 'family': 'Inkling 2'},
    # Inkling 2 Small (Thinking Machines, 594B MoE / 17B active, multimodal,
    # Apache 2.0). Official weights are already NVFP4 (modelopt) — 393 GB.
    {'slug': 'inkling2-small-nvfp4', 'name': 'Inkling 2 Small (594B MoE, NVFP4)',  'repo': 'thinkingmachines/Inkling-2-Small',        'size': '~393 GB', 'vram': None, 'family': 'Inkling 2'},
    {'slug': 'inkling2-small-mxfp8', 'name': 'Inkling 2 Small (594B MoE, MXFP8)',  'repo': 'thinkingmachines/Inkling-2-Small-MXFP8',  'size': '~623 GB', 'vram': None, 'family': 'Inkling 2'},
    {'slug': 'minicpm5-2b',      'name': 'MiniCPM5 2B (BF16)',      'repo': 'openbmb/MiniCPM5-2B',             'size': '~5 GB',   'vram': 16, 'family': 'MiniCPM5'},
    {'slug': 'ive-4b',           'name': 'IVE-4B (BF16)',         'repo': 'illuin/IVE-4B',                  'size': '~4.5 GB', 'vram': None, 'family': 'IVE (illuin)'},
    {'slug': 'ivonnet-0.8b',     'name': 'Ivonnet-0.8B (BF16)',   'repo': 'illuin/Ivonnet-0.8B',            'size': '~0.9 GB', 'vram': None, 'family': 'Ivonnet (illuin)'},
    {'slug': 'gpt-oss-20b',      'name': 'GPT-OSS 20B (MXFP4)',   'repo': 'openai/gpt-oss-20b',            'size': '~16 GB',  'vram': 16, 'family': 'GPT-OSS'},

    # --- Late-2026 releases, chosen for what a 16/24/32 GB card can actually hold.
    # Meta Muse Glimmer 1.5 (Dec 2026): 30B multimodal, Apache 2.0. Its INT4 /
    # NVFP4 checkpoints are the cheapest 4-bit 30B class around — 16-17 GB of
    # weights, and it reads images and video as well as text.
    {'slug': 'muse-glimmer-30b-int4',  'name': 'Meta Muse Glimmer 1.5 30B (INT4)',  'repo': 'meta-models/Muse-Glimmer-1.5-30B-INT4',  'size': '~16 GB', 'vram': 24, 'family': 'Meta Muse Glimmer'},
    {'slug': 'muse-glimmer-30b-nvfp4', 'name': 'Meta Muse Glimmer 1.5 30B (NVFP4)', 'repo': 'meta-models/Muse-Glimmer-1.5-30B-NVFP4', 'size': '~17 GB', 'vram': 32, 'family': 'Meta Muse Glimmer'},
    # NVIDIA Nemotron 3 / 3.5: sparse MoE (30B total, 3B active) so throughput
    # stays high on a small card. NVFP4 is the 4-bit line, FP8 the 8-bit one.
    {'slug': 'nemotron-3-nano-30b-nvfp4', 'name': 'NVIDIA Nemotron 3 Nano 30B-A3B (NVFP4)', 'repo': 'nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-NVFP4', 'size': '~19 GB', 'vram': 24, 'family': 'NVIDIA Nemotron'},
    {'slug': 'nemotron-3.5-lightning-30b-nvfp4', 'name': 'NVIDIA Nemotron 3.5 Lightning 30B-A3B (NVFP4)', 'repo': 'nvidia/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-NVFP4', 'size': '~22 GB', 'vram': 32, 'family': 'NVIDIA Nemotron'},
    {'slug': 'nemotron-3-nano-30b-fp8', 'name': 'NVIDIA Nemotron 3 Nano 30B-A3B (FP8)', 'repo': 'nvidia/NVIDIA-Nemotron-3-Nano-30B-A3B-FP8', 'size': '~33 GB', 'vram': 48, 'family': 'NVIDIA Nemotron'},
    # The ~100 GB class: only a multi-card rig reaches these, but they are the
    # biggest open-weights that 4-bit makes reachable at all.
    {'slug': 'nemotron-3-super-120b-nvfp4', 'name': 'NVIDIA Nemotron 3 Super 120B-A12B (NVFP4)', 'repo': 'nvidia/NVIDIA-Nemotron-3-Super-120B-A12B-NVFP4', 'size': '~80 GB', 'vram': None, 'family': 'NVIDIA Nemotron'},
    # Mistral: Ministral 3 14B FP8, and Mistral 5 Nano (a.k.a. NemoChonk
    # 95B-A7B), whose published weights are already 4-bit (MXFP4 experts).
    {'slug': 'ministral-3-14b-fp8', 'name': 'Mistral Ministral 3 14B (FP8)', 'repo': 'mistralai/Ministral-3-14B-Instruct-2512-FP8', 'size': '~31 GB', 'vram': 48, 'family': 'Mistral'},
    {'slug': 'mistral-5-nano-95b-mxfp4', 'name': 'Mistral 5 Nano 95B-A7B (MXFP4)', 'repo': 'mistralai/NemoChonk-Nano-95B-A7B-Preview', 'size': '~63 GB', 'vram': None, 'family': 'Mistral 5'},

    # --- December 2026 releases, 4-bit first. Nothing here is filtered by what
    # one machine can hold: the sizes are the repos' real safetensors bytes and
    # the vram class is left unset when the model is multi-card or host-RAM
    # territory, so the user decides whether their rig reaches it.
    # DeepSeek V4.1 Flash 1214 (Dec 14, MIT, vision): a 763B-parameter MoE whose
    # published weights already run ~0.67 bytes/param, so the official checkpoint
    # IS the cheap rung — 510 GB, no separate 4-bit build needed.
    {'slug': 'deepseek-v41-flash-1214', 'name': 'DeepSeek V4.1 Flash 1214 (763B MoE, FP4)', 'repo': 'deepseek-ai/DeepSeek-V4.1-Flash-1214', 'size': '~510 GB', 'vram': None, 'family': 'DeepSeek V4.1'},
    # Mistral 5 Flash (NemoChonk 422B-A24B, Dec 18): the big sibling of Nano,
    # also published pre-quantised (MXFP4 experts). Ungated, unlike most of
    # Mistral's repos.
    {'slug': 'mistral-5-flash-422b-mxfp4', 'name': 'Mistral 5 Flash 422B-A24B (MXFP4)', 'repo': 'mistralai/NemoChonk-Flash-422B-A24B-Preview', 'size': '~258 GB', 'vram': None, 'family': 'Mistral 5'},
    # NVIDIA Nemotron Labs Cascade 3 (Dec 19): 30B-A3B Mamba2/MoE hybrid. NVIDIA
    # ships BF16 only — the 4-bit rungs are on the GGUF side.
    {'slug': 'nemotron-cascade-3-30b', 'name': 'NVIDIA Nemotron Labs Cascade 3 30B-A3B (BF16)', 'repo': 'nvidia/Nemotron-Labs-Cascade-3-30B-A3B', 'size': '~63 GB', 'vram': None, 'family': 'NVIDIA Nemotron'},
    # NVIDIA's own NVFP4 build of Qwen4 35B-A3B (Dec 17), next to RadixArk's.
    {'slug': 'qwen4-35b-a3b-nvfp4-nvidia', 'name': 'Qwen4 35B-A3B (MoE, NVFP4, NVIDIA)', 'repo': 'nvidia/Qwen4-35B-A3B-NVFP4', 'size': '~47 GB', 'vram': None, 'family': 'Qwen4 35B-A3B'},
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
    # Gemma 4 (Oct/Nov 2026): E2B/E4B any-to-any, 12B dense, 26B-A4B MoE, 31B
    # dense. Google's QAT Q4_0 files are the quality-per-byte pick; Unsloth's
    # dynamic quants cover the small-card and two-card ends. The 31B gets one
    # entry per card size it fits (16/24/32/48). 12B/26B/31B are vision models —
    # the mmproj-*.gguf sidecar lives in the same repo (not auto-fetched).
    {'slug': 'gemma4-e2b',       'name': 'Gemma 4 E2B (any-to-any, Q4_0)', 'repo': 'ggml-org/gemma-4-E2B-it-GGUF', 'file': 'gemma-4-E2B-it-Q4_0.gguf',  'size': '~2.9 GB',  'vram': 16, 'family': 'Gemma 4'},
    {'slug': 'gemma4-e4b',       'name': 'Gemma 4 E4B (any-to-any, Q4_0)', 'repo': 'ggml-org/gemma-4-E4B-it-GGUF', 'file': 'gemma-4-E4B-it-Q4_0.gguf',  'size': '~4.6 GB',  'vram': 16, 'family': 'Gemma 4'},
    {'slug': 'gemma4-12b',       'name': 'Gemma 4 12B (Q4_0)',           'repo': 'google/gemma-4-12B-it-qat-q4_0-gguf', 'file': 'gemma-4-12b-it-qat-q4_0.gguf',  'size': '~7 GB',    'vram': 16, 'family': 'Gemma 4'},
    {'slug': 'gemma4-26b-a4b',   'name': 'Gemma 4 26B-A4B (MoE, Q4_0)', 'repo': 'google/gemma-4-26B-A4B-it-qat-q4_0-gguf', 'file': 'gemma-4-26B_q4_0-it.gguf',  'size': '~14.4 GB', 'vram': 16, 'family': 'Gemma 4'},
    {'slug': 'gemma4-26b-a4b-q4kxl', 'name': 'Gemma 4 26B-A4B (MoE, UD-Q4_K_XL)', 'repo': 'unsloth/gemma-4-26B-A4B-it-GGUF', 'file': 'gemma-4-26B-A4B-it-UD-Q4_K_XL.gguf', 'size': '~17 GB', 'vram': 24, 'family': 'Gemma 4'},
    {'slug': 'gemma4-31b-iq3xxs', 'name': 'Gemma 4 31B (UD-IQ3_XXS)',    'repo': 'unsloth/gemma-4-31B-it-GGUF', 'file': 'gemma-4-31B-it-UD-IQ3_XXS.gguf', 'size': '~12 GB',  'vram': 16, 'family': 'Gemma 4'},
    {'slug': 'gemma4-31b',       'name': 'Gemma 4 31B (Q4_0)',           'repo': 'google/gemma-4-31B-it-qat-q4_0-gguf', 'file': 'gemma-4-31B_q4_0-it.gguf',     'size': '~17.7 GB', 'vram': 24, 'family': 'Gemma 4'},
    {'slug': 'gemma4-31b-q4kxl', 'name': 'Gemma 4 31B (UD-Q4_K_XL)',     'repo': 'unsloth/gemma-4-31B-it-GGUF', 'file': 'gemma-4-31B-it-UD-Q4_K_XL.gguf', 'size': '~19 GB',  'vram': 32, 'family': 'Gemma 4'},
    {'slug': 'gemma4-31b-q8kxl', 'name': 'Gemma 4 31B (UD-Q8_K_XL)',     'repo': 'unsloth/gemma-4-31B-it-GGUF', 'file': 'gemma-4-31B-it-UD-Q8_K_XL.gguf', 'size': '~35 GB',  'vram': 48, 'family': 'Gemma 4'},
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

    # --- Late-2026 releases, 4-bit first. Sizes are the real GGUF bytes from the
    # HF tree API. Small models get one entry per card size they fit; the big
    # MoEs get one entry per quant rung their repo publishes, with vram unset —
    # which of those a rig can hold is the user's decision, not the catalog's.
    # These archs (Muse Glimmer, Mistral 5 / NemoChonk, Nemotron 3.5, DeepSeek
    # V4.1, Nemotron Cascade 3) need a CURRENT llama.cpp / LM Studio build — an
    # older engine refuses them.
    # Meta Muse Glimmer 1.5 30B (Dec 2026, Apache 2.0, multimodal): 30B dense at
    # ~16 GB of weights is the best 4-bit-per-GB deal in the field right now.
    {'slug': 'muse-glimmer-30b-iq3xxs', 'name': 'Meta Muse Glimmer 1.5 30B (UD-IQ3_XXS)', 'repo': 'unsloth/Muse-Glimmer-1.5-30B-GGUF', 'file': 'Muse-Glimmer-1.5-30B-UD-IQ3_XXS.gguf', 'size': '~13 GB', 'vram': 16, 'family': 'Meta Muse Glimmer'},
    {'slug': 'muse-glimmer-30b-q4kxl',  'name': 'Meta Muse Glimmer 1.5 30B (UD-Q4_K_XL)', 'repo': 'unsloth/Muse-Glimmer-1.5-30B-GGUF', 'file': 'Muse-Glimmer-1.5-30B-UD-Q4_K_XL.gguf', 'size': '~16 GB', 'vram': 24, 'family': 'Meta Muse Glimmer'},
    {'slug': 'muse-glimmer-30b-q6kxl',  'name': 'Meta Muse Glimmer 1.5 30B (UD-Q6_K_XL)', 'repo': 'unsloth/Muse-Glimmer-1.5-30B-GGUF', 'file': 'Muse-Glimmer-1.5-30B-UD-Q6_K_XL.gguf', 'size': '~26 GB', 'vram': 32, 'family': 'Meta Muse Glimmer'},
    # NVIDIA Nemotron 3 Nano 30B-A3B: MoE, 3B active — fast on a modest card.
    # Omni variant is the multimodal one (ggml-org quants, needs its mmproj sidecar).
    {'slug': 'nemotron-3-nano-iq4xs',  'name': 'NVIDIA Nemotron 3 Nano 30B-A3B (IQ4_XS)',  'repo': 'unsloth/Nemotron-3-Nano-30B-A3B-GGUF', 'file': 'Nemotron-3-Nano-30B-A3B-IQ4_XS.gguf', 'size': '~18 GB', 'vram': 24, 'family': 'NVIDIA Nemotron'},
    {'slug': 'nemotron-3-nano-q5km',   'name': 'NVIDIA Nemotron 3 Nano 30B-A3B (Q5_K_M)',  'repo': 'unsloth/Nemotron-3-Nano-30B-A3B-GGUF', 'file': 'Nemotron-3-Nano-30B-A3B-Q5_K_M.gguf', 'size': '~26 GB', 'vram': 32, 'family': 'NVIDIA Nemotron'},
    {'slug': 'nemotron-3-nano-omni-q4km', 'name': 'NVIDIA Nemotron 3 Nano Omni 30B-A3B (Q4_K_M, vision)', 'repo': 'ggml-org/NVIDIA-Nemotron-3-Nano-Omni-30B-A3B-GGUF', 'file': 'NVIDIA-Nemotron-3-Nano-Omni-30B-A3B-Q4_K_M.gguf', 'size': '~22 GB', 'vram': 24, 'family': 'NVIDIA Nemotron'},

    # NVIDIA Nemotron Labs Cascade 3 30B-A3B (Dec 19, Apache 2.0): Mamba2/MoE
    # hybrid, 3B active. No Unsloth build yet — netprojects' ladder is the one
    # with the full quant spread (IQ4_NL 18 GB up to Q8_0 34 GB).
    {'slug': 'nemotron-cascade-3-iq4nl', 'name': 'NVIDIA Nemotron Labs Cascade 3 30B-A3B (IQ4_NL)', 'repo': 'netprojects/Nemotron-Labs-Cascade-3-30B-A3B-GGUF', 'file': 'Nemotron-Labs-Cascade-3-30B-A3B-IQ4_NL.gguf', 'size': '~18 GB', 'vram': 24, 'family': 'NVIDIA Nemotron'},
    {'slug': 'nemotron-cascade-3-q4kxl', 'name': 'NVIDIA Nemotron Labs Cascade 3 30B-A3B (Q4_K_XL)', 'repo': 'netprojects/Nemotron-Labs-Cascade-3-30B-A3B-GGUF', 'file': 'Nemotron-Labs-Cascade-3-30B-A3B-Q4_K_XL.gguf', 'size': '~23 GB', 'vram': 32, 'family': 'NVIDIA Nemotron'},
    {'slug': 'nemotron-cascade-3-q5km',  'name': 'NVIDIA Nemotron Labs Cascade 3 30B-A3B (Q5_K_M)',  'repo': 'netprojects/Nemotron-Labs-Cascade-3-30B-A3B-GGUF', 'file': 'Nemotron-Labs-Cascade-3-30B-A3B-Q5_K_M.gguf', 'size': '~26 GB', 'vram': 32, 'family': 'NVIDIA Nemotron'},
    # Mistral 5 Flash (NemoChonk 422B-A24B, Dec 18): ggml-org's quants, sharded
    # flat in the repo. Vision needs mmproj-*.gguf (~1.9 GB) and the mtp-*.gguf
    # speculative head sits alongside — neither is auto-downloaded.
    {'slug': 'mistral-5-flash-mxfp4', 'name': 'Mistral 5 Flash 422B-A24B (MXFP4)', 'repo': 'ggml-org/NemoChonk-Flash-422B-A24B-Preview-GGUF', 'file': 'NemoChonk-Flash-422B-A24B-Preview-MXFP4-*.gguf', 'size': '~233 GB', 'vram': None, 'family': 'Mistral 5'},
    {'slug': 'mistral-5-flash-q2k',   'name': 'Mistral 5 Flash 422B-A24B (Q2_K)',   'repo': 'ggml-org/NemoChonk-Flash-422B-A24B-Preview-GGUF', 'file': 'NemoChonk-Flash-422B-A24B-Preview-Q2_K-*.gguf',   'size': '~192 GB', 'vram': None, 'family': 'Mistral 5'},
    # DeepSeek V4.1 Flash 1214 (Dec 14, MIT, vision): Unsloth's quants live in
    # per-quant SUBDIRECTORIES, so the globs carry a leading '*' (the hf CLI's
    # --include matches the full repo path, like the Inkling 2 Small rows).
    # Labelled by the repo's measured bytes, NOT a bits-per-weight claim: this
    # repo's advertised param count and its file sizes disagree, and the
    # Q4_K_XL and Q8_K_XL directories weigh the same — the download size is the
    # only honest number here.
    {'slug': 'deepseek-v41-flash-q4kxl', 'name': 'DeepSeek V4.1 Flash 1214 (763B MoE, UD-Q4_K_XL)', 'repo': 'unsloth/DeepSeek-V4.1-Flash-1214-GGUF', 'file': '*UD-Q4_K_XL-*.gguf', 'size': '~507 GB', 'vram': None, 'family': 'DeepSeek V4.1'},
    {'slug': 'deepseek-v41-flash-iq3xxs', 'name': 'DeepSeek V4.1 Flash 1214 (763B MoE, UD-IQ3_XXS)', 'repo': 'unsloth/DeepSeek-V4.1-Flash-1214-GGUF', 'file': '*UD-IQ3_XXS-*.gguf', 'size': '~395 GB', 'vram': None, 'family': 'DeepSeek V4.1'},
    {'slug': 'deepseek-v41-flash-q2kxl', 'name': 'DeepSeek V4.1 Flash 1214 (763B MoE, UD-Q2_K_XL)', 'repo': 'unsloth/DeepSeek-V4.1-Flash-1214-GGUF', 'file': '*UD-Q2_K_XL-*.gguf', 'size': '~335 GB', 'vram': None, 'family': 'DeepSeek V4.1'},
    {'slug': 'deepseek-v41-flash-iq1s',  'name': 'DeepSeek V4.1 Flash 1214 (763B MoE, UD-IQ1_S)',  'repo': 'unsloth/DeepSeek-V4.1-Flash-1214-GGUF', 'file': '*UD-IQ1_S-*.gguf',   'size': '~233 GB', 'vram': None, 'family': 'DeepSeek V4.1'},
    # Nemotron 3.5 Bolt E4B (Dec 2026): small, multimodal, quick on any card.
    {'slug': 'nemotron-3.5-bolt-e4b-q4kxl', 'name': 'NVIDIA Nemotron 3.5 Bolt E4B (UD-Q4_K_XL)', 'repo': 'unsloth/NVIDIA-Nemotron-3.5-Bolt-E4B-GGUF', 'file': 'NVIDIA-Nemotron-3.5-Bolt-E4B-UD-Q4_K_XL.gguf', 'size': '~5 GB', 'vram': 16, 'family': 'NVIDIA Nemotron'},
    # Mistral 5 (Dec 2026). Nano is 95B-A7B: at 4-bit it wants ~53 GB, so the
    # single-card entries below are Unsloth's dynamic low-bit quants — the
    # honest way to run this one on 32 GB (or both cards of a 48 GB rig).
    {'slug': 'mistral-5-nano-iq2xxs', 'name': 'Mistral 5 Nano 95B-A7B (UD-IQ2_XXS)', 'repo': 'unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF', 'file': 'NemoChonk-Nano-95B-A7B-Preview-UD-IQ2_XXS.gguf', 'size': '~27 GB', 'vram': 32, 'family': 'Mistral 5'},
    {'slug': 'mistral-5-nano-iq3xxs', 'name': 'Mistral 5 Nano 95B-A7B (UD-IQ3_XXS)', 'repo': 'unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF', 'file': 'NemoChonk-Nano-95B-A7B-Preview-UD-IQ3_XXS.gguf', 'size': '~41 GB', 'vram': 48, 'family': 'Mistral 5'},
    # Mistral Small 4 119B: the other ~100 GB class pick, same low-bit logic.
    {'slug': 'mistral-small-4-iq2xxs', 'name': 'Mistral Small 4 119B (UD-IQ2_XXS)', 'repo': 'unsloth/Mistral-Small-4-119B-2603-GGUF', 'file': 'Mistral-Small-4-119B-2603-UD-IQ2_XXS.gguf', 'size': '~35 GB', 'vram': 48, 'family': 'Mistral Small 4'},
    {'slug': 'mistral-small-4-iq3xxs', 'name': 'Mistral Small 4 119B (UD-IQ3_XXS)', 'repo': 'unsloth/Mistral-Small-4-119B-2603-GGUF', 'file': 'Mistral-Small-4-119B-2603-UD-IQ3_XXS.gguf', 'size': '~43 GB', 'vram': 48, 'family': 'Mistral Small 4'},
    # Ministral 3 14B (Dec 2026): the small dense Mistral, comfortable anywhere.
    {'slug': 'ministral-3-14b-iq4xs', 'name': 'Mistral Ministral 3 14B (IQ4_XS)', 'repo': 'unsloth/Ministral-3-14B-Instruct-2512-GGUF', 'file': 'Ministral-3-14B-Instruct-2512-IQ4_XS.gguf', 'size': '~7.4 GB', 'vram': 16, 'family': 'Ministral 3'},
    {'slug': 'ministral-3-14b-q6kxl', 'name': 'Mistral Ministral 3 14B (UD-Q6_K_XL)', 'repo': 'unsloth/Ministral-3-14B-Instruct-2512-GGUF', 'file': 'Ministral-3-14B-Instruct-2512-UD-Q6_K_XL.gguf', 'size': '~12 GB', 'vram': 16, 'family': 'Ministral 3'},
]


# ---------------------------------------------------------------------------
# Dynamic Unsloth GGUF catalog (Backend Installers → Unsloth card).
#
# A curated list goes stale fast — Unsloth re-ships quantizations weekly.
# This is fetched LIVE from the HuggingFace API: the 30 most-downloaded
# unsloth/* repos that contain GGUF files, presented newest-release-first.
# Per-file sizes come from the repo tree API so the quant dropdown shows
# real numbers, with a recommended default (Unsloth's own UD quants first,
# then classic 4-bit). Cached in memory for 30 min and persisted to
# data/unsloth_catalog.json so the card still opens offline.

import json as _json
import os as _os
import re as _re
import time as _time
import urllib.request as _url

_UNSLOTH_TTL = 1800
_UNSLOTH_CACHE_FILE = _os.path.join(_os.path.dirname(__file__), 'data', 'unsloth_catalog.json')
_unsloth_cache = {'ts': 0.0, 'models': None, 'fetched_at': ''}

# Unsloth's dynamic quants first, then classic 4-bit, then anything 4-bit-ish.
_UNSLOTH_PREF = ['UD-IQ4_XS', 'UD-Q4_K_XL', 'UD-Q4_K_M', 'UD-Q3_K_XL', 'IQ4_XS',
                 'Q4_K_XL', 'Q4_K_M', 'Q5_K_M', 'IQ3_XXS', 'Q4_K_S', 'Q3_K_M', 'Q8_0']


def _hf_json(url, timeout=20):
    req = _url.Request(url, headers={'User-Agent': 'llm-manager-catalog'})
    with _url.urlopen(req, timeout=timeout) as r:
        return _json.loads(r.read().decode('utf-8', 'replace'))


def _unsloth_sidecar(fn):
    """mmproj vision projectors and MTP/dflash heads are not standalone model
    files — the picker never offers them. BF16 copies are excluded too (raw
    weights, not a practical local download). Multi-part shards ARE offered,
    as a whole-quant group (see _fetch_unsloth_models)."""
    b = fn.rsplit('/', 1)[-1].lower()
    d = fn.lower()
    return (b.startswith('mmproj') or b.startswith('mtp-') or b.startswith('dflash-')
            or 'shared-' in b or d.startswith('mtp/') or d.startswith('bf16/')
            or '-bf16' in b)


def _unsloth_quant(stem, fn):
    """Quant tag. Newer Unsloth repos organize by directory (UD-IQ4_XS/model.gguf)
    — the directory is the quant; older ones use one flat file per quant, where
    the tag is the file name after the repo's common stem."""
    if '/' in fn:
        return fn.split('/', 1)[0]
    q = fn[:-5]
    if stem and q.lower().startswith(stem.lower()):
        q = q[len(stem):]
    return q.lstrip('-_') or fn[:-5]


def _fetch_unsloth_models():
    repos = _hf_json('https://huggingface.co/api/models?author=unsloth'
                     '&sort=downloads&direction=-1&limit=150&full=true', timeout=30)
    picked = [m for m in repos
              if any((s.get('rfilename') or '').lower().endswith('.gguf')
                     for s in (m.get('siblings') or []))][:30]
    out = []
    for m in picked:
        rid = m.get('modelId') or m.get('_id') or ''
        name = _re.sub(r'-GGUF$', '', rid.split('/', 1)[-1], flags=_re.I)
        files = []
        try:
            tree = _hf_json(f'https://huggingface.co/api/models/{rid}/tree/main?recursive=true',
                            timeout=20)
            ggufs = [t for t in tree
                     if t.get('type') == 'file'
                     and (t.get('path') or '').lower().endswith('.gguf')
                     and not _unsloth_sidecar(t['path'])]

            def _tsize(t):
                return int((t.get('lfs') or {}).get('size') or t.get('size') or 0)

            # Newer Unsloth repos keep big quants as multi-part shards, one
            # folder per quant (UD-Q4_K_XL/model-00001-of-00006.gguf). A
            # single shard is useless — offer the whole group as an include
            # glob; download_gguf_model.sh passes it to `hf --include` and
            # flattens the shards into the slug dir, where llama.cpp stitches
            # them back by name.
            singles, groups = [], {}
            for t in ggufs:
                p = t['path']
                if '-of-' in p.rsplit('/', 1)[-1].lower():
                    if '/' in p:
                        key = ('dir', p.rsplit('/', 1)[0])
                    else:
                        key = ('root', _re.sub(r'-\d{4,5}-of-\d{4,5}.*$', '', p))
                    groups.setdefault(key, []).append(t)
                else:
                    singles.append(t)
            stem = ''
            paths = [t['path'] for t in singles]
            if paths:
                stem = _os.path.commonprefix(paths)
                stem = stem[:stem.rfind('.') + 1] if '.' in stem else stem
            for t in singles:
                files.append({'file': t['path'], 'size': _tsize(t),
                              'quant': _unsloth_quant(stem, t['path'])})
            for (gkind, key), parts in groups.items():
                if len(parts) < 2 and gkind == 'dir':
                    continue  # lone shard in a folder: skip, something is off
                quant = key.rsplit('/', 1)[-1] if gkind == 'dir' else \
                    _re.sub(r'^.*?(?=(UD-|SFT-|IQ?\d_|Q\d_))', '', key).rstrip('-_') or key
                glob = f'{key}/*' if gkind == 'dir' else f'{key}-*-of-*.gguf'
                files.append({'file': glob, 'size': sum(_tsize(p) for p in parts),
                              'quant': _re.sub(r'^(UD-|SFT-)', '', quant),
                              'shards': len(parts)})
        except Exception:
            files = []  # tree fetch failed: row shows, download disabled
        files.sort(key=lambda f: f['size'])
        recommended = None
        byq = {f['quant'].upper(): f for f in files}
        for pref in _UNSLOTH_PREF:
            for q, f in byq.items():
                if pref in q:
                    recommended = f
                    break
            if recommended:
                break
        if not recommended and files:
            mid = [f for f in files if f['size'] >= 3e9]
            recommended = mid[0] if mid else files[0]
        rec_bytes = recommended['size'] if recommended else 0
        tier = ('small' if rec_bytes < 3e9 else 'medium' if rec_bytes < 12e9 else 'large')
        out.append({'repo': rid, 'name': name,
                    'slug': _re.sub(r'[^a-z0-9._-]+', '-', rid.split('/', 1)[-1].lower()),
                    'downloads': m.get('downloads') or 0,
                    'likes': m.get('likes') or 0,
                    'updated': (m.get('lastModified') or '')[:10],
                    'files': files,
                    'recommended': (recommended or {}).get('file'),
                    'size': rec_bytes, 'tier': tier})
    out.sort(key=lambda e: e.get('updated') or '', reverse=True)  # newest releases first
    return out


def get_unsloth_models(refresh=False):
    now = _time.time()
    if not refresh and _unsloth_cache['models'] and now - _unsloth_cache['ts'] < _UNSLOTH_TTL:
        return {'models': _unsloth_cache['models'], 'fetched_at': _unsloth_cache['fetched_at'],
                'source': 'cache'}
    try:
        models = _fetch_unsloth_models()
        fetched_at = _time.strftime('%Y-%m-%dT%H:%M:%S')
        _unsloth_cache.update({'ts': now, 'models': models, 'fetched_at': fetched_at})
        try:
            _os.makedirs(_os.path.dirname(_UNSLOTH_CACHE_FILE), exist_ok=True)
            with open(_UNSLOTH_CACHE_FILE, 'w', encoding='utf-8') as fh:
                _json.dump({'fetched_at': fetched_at, 'models': models}, fh)
        except OSError:
            pass
        return {'models': models, 'fetched_at': fetched_at, 'source': 'live'}
    except Exception as e:
        # Offline / HF hiccup: serve the last good catalog from disk.
        try:
            with open(_UNSLOTH_CACHE_FILE, encoding='utf-8') as fh:
                blob = _json.load(fh)
            return {'models': blob['models'], 'fetched_at': blob.get('fetched_at', ''),
                    'source': 'stale', 'error': str(e)[:120]}
        except (OSError, ValueError, KeyError):
            return {'models': [], 'fetched_at': '', 'source': 'none', 'error': str(e)[:120]}
