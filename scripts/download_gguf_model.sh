#!/usr/bin/env bash
# vllm-model-manager: download a GGUF model for the llama.cpp loader.
#
# Usage: download_gguf_model.sh <repo> <file> <slug> [dest_root]
#   repo:  HF repo name (e.g. bartowski/Qwen4-35B-A3B-GGUF)
#   file:  the specific GGUF file to download (e.g. Qwen4-35B-A3B-Q4_K_M.gguf)
#   slug:  model slug (used as the download dir name)
#   dest_root: optional scan root to download under (a mounted drive, e.g.
#     /mnt/data) — defaults to ~/models/gguf. The manager validates it is a
#     scanned model location before ever calling this.
#
# Same curated catalog as the LM Studio downloader — the file lands under
# ~/models/gguf/<slug>/, which is the dir the manager's GGUF scan reads
# (platform config gguf_dirs), so the model browser picks it up for every
# GGUF loader (llama.cpp, LM Studio via path, …).
#
# Idempotent: re-running is a no-op when the file is already present.
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

REPO="${1:?repo required}"
FILE="${2:?file required}"
SLUG="${3:?slug required}"
MODELS_DIR="${4:-${HOME}/models/gguf}"
DEST="$MODELS_DIR/$SLUG"
mkdir -p "$DEST"

# Resolve a working `hf` (Hugging Face CLI). Prefer the global `hf`; otherwise
# create a throwaway venv (system Python on Arch/CachyOS is PEP 668 externally
# managed, so a plain `pip install` fails).
if command -v hf >/dev/null 2>&1; then
  HF="hf"
elif python3 -c 'import huggingface_hub' >/dev/null 2>&1; then
  HF="python3 -m huggingface_hub.cli.hf"
else
  log "No 'hf' on PATH — creating a venv for the download…"
  HF_VENV="$HOME/.cache/paiton-hf-venv"
  python3 -m venv "$HF_VENV" || { log "ERROR: could not create a venv (install python3-venv)"; exit 1; }
  "$HF_VENV/bin/pip" install -q huggingface_hub || { log "ERROR: could not install huggingface_hub in the venv"; exit 1; }
  HF="$HF_VENV/bin/python -m huggingface_hub.cli.hf"
fi

log "Downloading $REPO/$FILE → $DEST"
$HF download "$REPO" --include "$FILE" --local-dir "$DEST"

# New Unsloth repos organize quants into subfolders (UD-IQ4_XS/model.gguf) and
# the hf CLI preserves that layout; the model scan reads files at the top of
# each slug dir — flatten, naming bare model.gguf files after the repo+quant.
while IFS= read -r f; do
  d=$(basename "$(dirname "$f")")
  b=$(basename "$f")
  case "$b" in model.gguf) b="${SLUG}-${d}.gguf" ;; esac
  mv -f "$f" "$DEST/$b"
done < <(find "$DEST" -mindepth 2 -type f -name '*.gguf')
find "$DEST" -mindepth 1 -type d -empty -delete 2>/dev/null || true

log "GGUF model $SLUG ready at $DEST"
log "Pick it on any llama.cpp service card (model browser scans ~/models/gguf)."
