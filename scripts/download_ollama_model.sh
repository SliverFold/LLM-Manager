#!/usr/bin/env bash
# vllm-model-manager: pull a curated GGUF repo into Ollama.
#
# Usage: download_ollama_model.sh <repo> <quant> <slug>
#   repo:   HF repo name (e.g. bartowski/Qwen4-35B-A3B-GGUF)
#   quant:  quantization tag from the curated file name (e.g. Q4_K_M);
#           empty → Ollama picks the repo default (Q4_K_M when present)
#   slug:   catalog slug (unused here, kept for consistent job args)
#
# Ollama pulls GGUF repos from Hugging Face natively (ollama pull
# hf.co/<repo>:<QUANT>, https://huggingface.co/docs/hub/ollama) — the model
# lands in Ollama's own store and shows up in `ollama list` as hf.co/…
#
# A pull needs the Ollama daemon; if it isn't running, this script starts a
# temporary one and shuts it down afterwards (nothing managed is disrupted —
# a live daemon is used as-is, never killed).
#
# Idempotent: re-running is a near no-op (ollama pull verifies digests).
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

REPO="${1:?repo required}"
QUANT="${2:-}"
# SLUG="${3:-}" — accepted for arg consistency; Ollama names models by repo.

command -v ollama >/dev/null 2>&1 || { log "ERROR: ollama not found — install Ollama first."; exit 1; }

TEMP_PID=""
cleanup() { [ -n "$TEMP_PID" ] && kill "$TEMP_PID" 2>/dev/null || true; }
trap cleanup EXIT

if ! ollama list >/dev/null 2>&1; then
  log "Ollama is not running — starting a temporary daemon for the pull…"
  nohup ollama serve >"${TMPDIR:-/tmp}/ollama_pull_daemon.log" 2>&1 &
  TEMP_PID=$!
  for _ in $(seq 1 30); do
    sleep 0.5
    ollama list >/dev/null 2>&1 && break
  done
  ollama list >/dev/null 2>&1 || { log "ERROR: temporary Ollama daemon did not come up (see ${TMPDIR:-/tmp}/ollama_pull_daemon.log)"; exit 1; }
fi

NAME="hf.co/$REPO"
[ -n "$QUANT" ] && NAME="$NAME:$QUANT"

log "Pulling $NAME into Ollama…"
ollama pull "$NAME"

log "Done — '$NAME' is listed in ollama list and selectable on any Ollama service card."
