#!/usr/bin/env bash
# vllm-model-manager: install a Paiton release model as a Docker container.
#
# Each Paiton chat/LLM model in the paiton-vllm-plugin repo has a Docker
# launcher. Two families:
#   - Qwen3.8 27B: the "known good" 3-bit W3A4 setup — a pre-built Paiton vLLM
#     image + pinned Qwen3.8 model weights + the exact serve flags.
#   - The others (GPT-OSS 20B, MiniCPM5 2B, Ornith 1.5, Qwen3-Coder 30B,
#     Qwen3.8 NEO CODER MAX): a pinned Paiton image that pulls/downloads its
#     own weights on first run (no separate weight download).
#
# Idempotent: re-running skips the image pull and weight downloads when they
# are already local (the log says so explicitly), and re-creates the
# container — that recreation is the only real work of an update.
#
# Usage: install_paiton.sh <model-slug> [port] [--download-only]
#                        [--kv-cache auto|kv4|fp8] [--context TOKENS]
#   model-slug: qwen4-35b | qwen4-35b-4bit | qwen38 | qwen38-mxfp4 | gpt-oss-20b |
#               minicpm5-2b | ornith-1.5 | qwen3-coder-30b | qwen38-neo-coder
#   port:       host port for the API (default per model)
#   --download-only: pull the image + download the weights for the model, but do
#               NOT start the container (for pre-downloading).
#   --kv-cache:   KV cache type (auto|kv4|fp8) — passed to the launcher
#   --context:    max context tokens (e.g. 262144 for 262K) — passed to the launcher
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

MODEL="${1:-qwen38}"
PORT="${2:-}"
DOWNLOAD_ONLY="${3:-}"

# Parse optional flags (KV cache + context) — only apply to qwen38/qwen38-mxfp4
KV_CACHE=""
CONTEXT=""
# Global default for the launcher branches (Inkling, Qwen4): download_weights
# also sets it, but those kinds never call it — under set -u an unbound
# PAITON_BASE would kill the start.
PAITON_BASE="${PAITON_BASE:-$HOME/paiton-vllm-plugin}"
while [ $# -gt 0 ]; do
  case "$1" in
    --kv-cache)  KV_CACHE="$2";  shift 2 ;;
    --context)   CONTEXT="$2";   shift 2 ;;
    --download-only) DOWNLOAD_ONLY="--download-only"; shift ;;
    *) break ;;
  esac
done

# --- Per-model config ---
case "$MODEL" in
  qwen4-35b)
    # Qwen4-35B-A3B 3-bit W3A8 (fastest; ~41 GB weights self-fetch on first
    # start into ~/paiton-models/qwen4-35b; 500K ctx, ~285 tok/s on one R9700).
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:qwen4-35b-a3b-rocm10-vllm029-20261205-r1"
    PORT="${PORT:-8044}"
    CONTAINER_NAME="paiton-qwen4-35b-$PORT"   # the launcher hardcodes this name
    KIND="qwen4"
    Q4_WEIGHTS="3bit"
    ;;
  qwen4-35b-4bit)
    # Qwen4-35B-A3B 4-bit W4A8 (most accurate; ~45 GB weights, 262K ctx,
    # ~230 tok/s). One image holds both weight sets.
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:qwen4-35b-a3b-rocm10-vllm029-20261205-r1"
    PORT="${PORT:-8045}"
    CONTAINER_NAME="paiton-qwen4-35b-$PORT"
    KIND="qwen4"
    Q4_WEIGHTS="4bit"
    ;;
  qwen38)
    CONTAINER_NAME="paiton-qwen38"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:qwen38-rocm10-vllm029-20261107-r2"
    IMAGE_SHA="sha256:efe8c3f3242330009822e97afa10c10fb4a83ec250eb5e5468abc6a6650278c8"
    PORT="${PORT:-8000}"
    KIND="qwen38"
    ;;
  qwen38-mxfp4)
    CONTAINER_NAME="paiton-qwen38-mxfp4"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:qwen38-rocm10-vllm029-20261107-r2"
    IMAGE_SHA="sha256:efe8c3f3242330009822e97afa10c10fb4a83ec250eb5e5468abc6a6650278c8"
    PORT="${PORT:-8001}"
    KIND="qwen38-mxfp4"
    ;;
  gpt-oss-20b)
    CONTAINER_NAME="paiton-gpt-oss"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:gpt-oss-20b-mxfp4-rdna4-v1.0.0"
    PORT="${PORT:-8020}"
    KIND="serve"
    ;;
  minicpm5-2b)
    CONTAINER_NAME="paiton-minicpm5-2b"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:minicpm5-2b-w4a16-rdna4-v1.0.0"
    PORT="${PORT:-8036}"
    KIND="serve"
    ;;
  ornith-1.5)
    CONTAINER_NAME="paiton-ornith"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:ornith15-mxfp4-rdna4-v1.0.0"
    PORT="${PORT:-8000}"
    KIND="serve"
    ;;
  qwen3-coder-30b)
    CONTAINER_NAME="paiton-qwen3-coder"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:qwen3-coder-30b-awq-rdna4-v1.0.0"
    PORT="${PORT:-8010}"
    KIND="serve"
    ;;
  qwen38-neo-coder)
    CONTAINER_NAME="paiton-qwen38-neo"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin@sha256:534287969135f581744ae481b578599468b0bf7ac9a4051b0941500e4c18da4d"
    PORT="${PORT:-8000}"
    KIND="serve"
    ;;
  inkling-2-mini)
    CONTAINER_NAME="paiton-inkling-2-mini"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:inkling-2-mini-rdna4-v1.3.0"
    PORT="${PORT:-8042}"
    KIND="launcher"
    ;;
  inkling-2-mini-w3)
    CONTAINER_NAME="paiton-inkling-2-mini-w3"
    IMAGE="ghcr.io/eliovp/paiton-vllm-plugin:inkling-2-mini-w3-rdna4-v1.3.0"
    PORT="${PORT:-8043}"
    KIND="launcher"
    ;;
  *)
    log "ERROR: unknown model slug '$MODEL' (expected qwen4-35b, qwen4-35b-4bit, qwen38, qwen38-mxfp4, gpt-oss-20b, minicpm5-2b, ornith-1.5, qwen3-coder-30b, qwen38-neo-coder, inkling-2-mini, or inkling-2-mini-w3)"
    exit 1
    ;;
esac

# --- 0. Preconditions ---
command -v docker >/dev/null 2>&1 || { log "ERROR: docker not found — install Docker first"; exit 1; }
# AMD GPU check (the images are ROCm-only)
if ! command -v rocm-smi >/dev/null 2>&1 && [ ! -d /opt/rocm ]; then
  log "ERROR: no AMD GPU stack found (rocm-smi / /opt/rocm) — the Paiton images are ROCm-only"
  exit 1
fi
log "GPU: $(rocm-smi --showproductname --json 2>/dev/null | grep -oE '"GFX Version": *"[^"]+"' | head -1 || echo 'AMD GPU')"
log "Model: $MODEL  Container: $CONTAINER_NAME  Port: $PORT"

# --- 1. Pull the pinned image (skip the pull if it's already local) ---
if [ "$KIND" = "qwen38" ] || [ "$KIND" = "qwen38-mxfp4" ]; then
  IMAGE_REF="$IMAGE@$IMAGE_SHA"
else
  IMAGE_REF="$IMAGE"
fi
if docker image inspect "$IMAGE_REF" >/dev/null 2>&1; then
  log "Image already present locally — skipping pull ($IMAGE_REF)"
else
  log "Image not local — pulling $IMAGE_REF…"
  if [ "$KIND" = "qwen38" ] || [ "$KIND" = "qwen38-mxfp4" ]; then
    docker pull "$IMAGE_REF" || docker pull "$IMAGE"
  else
    docker pull "$IMAGE"
  fi
fi
log "Image ready"

# GPU index for the R9700 (index 0 by default; override with PAITON_GPU)
GPU_INDEX="${PAITON_GPU:-0}"
ROCR_DEV="$(rocm-smi --showuniqueid --json 2>/dev/null | grep -oE '"Unique ID": *"[^"]+"' | head -1 | grep -oE '[a-f0-9]{16}' || true)"

# --- Qwen3.8 weight download (function, reusable by install and --download-only) ---
download_weights() {
  # Qwen3.8: download the pinned weights.
  # Two weight choices: 3-bit W3A4 (NVFP4 target + W3 int3 rotation + DFlash2
  # FP8 draft, the fastest) and MXFP4 (the most accurate, base download alone).
  PAITON_BASE="${PAITON_BASE:-$HOME/paiton-vllm-plugin}"
  DRAFT_DIR="$PAITON_BASE/model-cache/qwen38-dflash2"
  if [ "$KIND" = "qwen38" ]; then
    TARGET_DIR="$PAITON_BASE/model-cache/qwen38-nvfp4"
    W3ROT_DIR="$PAITON_BASE/model-cache/qwen38-w3rot-int3"
    TARGET_REPO="unsloth/Qwen3.8-27B-NVFP4"
    TARGET_REV="f0b7c9e722f5565102fff8481c99e4d86ae099c7"
  else
    TARGET_DIR="$PAITON_BASE/model-cache/qwen38-mxfp4"
    W3ROT_DIR=""
    TARGET_REPO="amd/Qwen3.8-27B-Quark-AWQ-MXFP4"
    TARGET_REV="5233554c5fa56afda40150556b95573c2d7d29c0"
  fi
  mkdir -p "$TARGET_DIR" "$DRAFT_DIR"
  if [ -n "$W3ROT_DIR" ]; then
    mkdir -p "$W3ROT_DIR"
  fi

  # Resolve a working `hf` (Hugging Face CLI). Prefer the global `hf`; otherwise
  # create a throwaway venv (system Python on Arch/CachyOS is PEP 668 externally
  # managed, so a plain `pip install` fails).
  if command -v hf >/dev/null 2>&1; then
    HF="hf"
  elif python3 -c 'import huggingface_hub' >/dev/null 2>&1; then
    HF="python3 -m huggingface_hub.cli.hf"
  else
    log "No 'hf' on PATH — creating a venv for the weight download…"
    HF_VENV="$HOME/.cache/paiton-hf-venv"
    python3 -m venv "$HF_VENV" || { log "ERROR: could not create a venv (install python3-venv)"; exit 1; }
    "$HF_VENV/bin/pip" install -q huggingface_hub || { log "ERROR: could not install huggingface_hub in the venv"; exit 1; }
    HF="$HF_VENV/bin/python -m huggingface_hub.cli.hf"
  fi
  _hf_download() { # $1=repo $2=revision $3=local-dir
    log "Downloading $1 (revision ${2:0:12}…) → $3"
    $HF download "$1" --revision "$2" --local-dir "$3"
  }
  if [ -f "$TARGET_DIR/config.json" ]; then
    log "Target weights already present — skipping download ($TARGET_DIR)"
  else
    _hf_download "$TARGET_REPO" "$TARGET_REV" "$TARGET_DIR"
  fi
  if [ -f "$DRAFT_DIR/config.json" ]; then
    log "DFlash2 draft already present — skipping download ($DRAFT_DIR)"
  else
    _hf_download "tcclaviger/Qwen3.8-27B-DFlash2-FP8" "ee0cb26a8279b7910cc28d82a8a3e15e4728d56f" "$DRAFT_DIR"
  fi
  if [ -n "$W3ROT_DIR" ]; then
    if [ -f "$W3ROT_DIR/config.json" ]; then
      log "W3Rot weights already present — skipping download ($W3ROT_DIR)"
    else
      _hf_download "EliovpAI/Qwen3.8-27B-W3Rot-INT3-Paiton-RDNA4" "aee42dfdb78e851462743120a575bf2d6f7b9882" "$W3ROT_DIR"
    fi
  fi
  log "Model weights ready"
}

# --- Download-only mode: image + weights, no container start ---
if [ "$DOWNLOAD_ONLY" = "--download-only" ]; then
  if [ "$KIND" = "qwen38" ] || [ "$KIND" = "qwen38-mxfp4" ]; then
    download_weights
  elif [ "$KIND" = "qwen4" ]; then
    # The Qwen4 image downloads and checksums its own weights (3-bit or
    # 4-bit set) into the cache dir; --download-only stops before serving.
    log "Downloading Qwen4-35B-A3B $Q4_WEIGHTS weights via the image entrypoint…"
    bash "$PAITON_BASE/models/Qwen4-35B-A3B/run-qwen4-35b.sh" \
      --cache "${HOME}/paiton-models/qwen4-35b" --weights "$Q4_WEIGHTS" --download-only
  fi
  log "Download complete for $MODEL (image + weights). No container started."
  exit 0
fi

# --- 2. Recreate the container (the only step that does real work on an update) ---
log "Recreating container '$CONTAINER_NAME' (port $PORT, GPU $GPU_INDEX) — the model restarts here (briefly offline)"
docker rm -f "$CONTAINER_NAME" 2>/dev/null || true

if [ "$KIND" = "qwen38" ] || [ "$KIND" = "qwen38-mxfp4" ]; then
  download_weights
  CACHE_DIR="$PAITON_BASE/runtime-cache/qwen38-rocm10-20261107"
  mkdir -p "$CACHE_DIR"

  # Delegate to the working launchers (run-3bit.sh / run-mxfp4.sh), which use
  # the tested launch-rocm10.py that sets RADIANCE_GDN_LAZY=0 (eager) when
  # prefix caching is enabled. The hand-written docker run command above was
  # missing that env var, which triggered the "ROCm10 external runtime lazy
  # port" error.
  export PAITON_TARGET_DIR="$TARGET_DIR"
  export PAITON_DRAFT_DIR="$DRAFT_DIR"
  export PAITON_W3ROT_DIR="${W3ROT_DIR:-}"
  export PAITON_CACHE_DIR="$CACHE_DIR"

  if [ "$KIND" = "qwen38" ]; then
    # 3-bit W3A4: NVFP4 target + W3 int3 rotation + DFlash2 FP8 draft, long
    # context (262K), vision, prefix caching.
    LAUNCH_ARGS=(
      --name "$CONTAINER_NAME"
      --port "$PORT"
      --mode long
      --vision
      --thinking on
      --host 127.0.0.1
      --detach
      --compile-cache
    )
    [ -n "$KV_CACHE" ] && LAUNCH_ARGS+=(--kv-cache "$KV_CACHE")
    [ -n "$CONTEXT" ]  && LAUNCH_ARGS+=(--context "$CONTEXT")
    bash "$PAITON_BASE/models/Qwen3.8-MXFP4-DFlash2/run-3bit.sh" "${LAUNCH_ARGS[@]}"
  else
    # MXFP4: the most accurate weights, from the base download alone — 220K
    # context, vision, thinking on.
    LAUNCH_ARGS=(
      --name "$CONTAINER_NAME"
      --port "$PORT"
      --mode long
      --vision
      --thinking on
      --host 127.0.0.1
      --detach
      --compile-cache
    )
    [ -n "$KV_CACHE" ] && LAUNCH_ARGS+=(--kv-cache "$KV_CACHE")
    [ -n "$CONTEXT" ]  && LAUNCH_ARGS+=(--context "$CONTEXT")
    bash "$PAITON_BASE/models/Qwen3.8-MXFP4-DFlash2/run-mxfp4.sh" "${LAUNCH_ARGS[@]}"
  fi
elif [ "$KIND" = "qwen4" ]; then
  # Qwen4-35B-A3B: delegate to the repo's run-qwen4-35b.sh — it finds the
  # R9700 by PCI id, mounts the weight cache, self-downloads the pinned
  # weights on first start, and hardcodes the container name
  # paiton-qwen4-35b-<port>. The launcher runs docker run in the foreground,
  # so background it with nohup (its stdout is the container log).
  mkdir -p "${HOME}/paiton-models/qwen4-35b"
  nohup bash "$PAITON_BASE/models/Qwen4-35B-A3B/run-qwen4-35b.sh" \
    --gpu "$GPU_INDEX" --cache "${HOME}/paiton-models/qwen4-35b" \
    --port "$PORT" --weights "$Q4_WEIGHTS" >> "/tmp/paiton-$MODEL-start.log" 2>&1 &
elif [ "$KIND" = "launcher" ]; then
  # Inkling 2 Mini: delegate to the repo's own serve-docker.sh — it pins the
  # right image (PAITON_W3=1 switches to the 3-bit build), mounts its cache,
  # and downloads the weights (3-bit experts included) on first start.
  CACHE_DIR="${HOME}/.cache/paiton-$MODEL"
  mkdir -p "$CACHE_DIR"
  export PAITON_PORT="$PORT" PAITON_CONTAINER="$CONTAINER_NAME" PAITON_CACHE="$CACHE_DIR"
  [ "$MODEL" = "inkling-2-mini-w3" ] && export PAITON_W3=1
  nohup bash "$PAITON_BASE/models/Inkling-2-Mini/serve-docker.sh" >> "/tmp/paiton-$MODEL-start.log" 2>&1 &
else
  # The other models: a pinned Paiton image that pulls/downloads its own weights
  # on first run. Container port is 8000 (or 8020/8036 for GPT-OSS/MiniCPM5).
  CONTAINER_PORT=8000
  case "$MODEL" in
    gpt-oss-20b) CONTAINER_PORT=8020 ;;
    minicpm5-2b) CONTAINER_PORT=8036 ;;
  esac
  CACHE_DIR="${HOME}/.cache/paiton-$MODEL"
  mkdir -p "$CACHE_DIR"
  docker run -d \
    --name "$CONTAINER_NAME" \
    --device /dev/kfd \
    --device /dev/dri \
    --group-add video \
    --ipc host \
    -e "HIP_VISIBLE_DEVICES=$GPU_INDEX" \
    -e "CUDA_VISIBLE_DEVICES=$GPU_INDEX" \
    -e "GPU_MAX_HW_QUEUES=1" \
    -p "$PORT:$CONTAINER_PORT" \
    -v "$CACHE_DIR:/models/cache" \
    "$IMAGE"
fi
log "Container started (first load ~3-4 min; wait for /health)"

# --- 3. Wait for health ---
log "Waiting for the server to become healthy…"
for _ in $(seq 1 90); do
  if curl -fsS "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    log "Paiton $MODEL healthy on :$PORT"
    log "API: http://127.0.0.1:$PORT/v1"
    exit 0
  fi
  sleep 5
done
log "WARNING: server not healthy yet — check 'docker logs $CONTAINER_NAME'"
log "API: http://127.0.0.1:$PORT/v1"
