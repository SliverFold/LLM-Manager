#!/usr/bin/env bash
# LLM-Manager: install llama.cpp (llama-server) from source — vendor-aware.
#
#   AMD ROCm:  git clone/fetch + CMake build with GGML_HIP=ON, targeting the
#              GPU archs found on this box (gfx* from rocminfo, e.g. gfx1201;
#              falls back to "native").
#   NVIDIA:    same, with GGML_CUDA=ON (requires the CUDA toolkit / nvcc).
#   CPU only:  no GPU vendor detected -> plain CPU build (works, slow).
#
# Idempotent: re-run = update in place (latest release tag + rebuild only when
# the checkout moved). The install lands in ~/llama.cpp (override: 1st arg):
#   ~/llama.cpp/            git checkout (bXXXX release tag)
#   ~/llama.cpp/install/    cmake --install prefix (bin/, lib/)
# and symlinks llama-server / llama-cli / llama-bench / llama-quantize into
# ~/.local/bin — the manager's service cards find them via the augmented PATH.
#
# Multi-GPU: with two cards, the default layer split ("split layers and KV
# across GPUs") is pipelined — pipeline parallelism. Per-card proportions via
# --tensor-split, main card via --main-gpu.

set -euo pipefail

log() { echo "[$(date '+%H:%M:%S')] $*"; }

# --- args: optional install dir (strip one quote pair, expand a leading ~) ---
DIR=""
for a in "$@"; do
  case "$a" in
    \"*\") a="${a:1:${#a}-2}" ;;
    \'*\') a="${a:1:${#a}-2}" ;;
  esac
  case "$a" in
    "~"*) a="$HOME${a:1}" ;;
  esac
  DIR="$a"
done
[ -n "$DIR" ] || DIR="$HOME/llama.cpp"

# --- PATH hardening: the manager job runs with a minimal PATH ---
export PATH="$HOME/.local/bin:/opt/rocm/bin:/usr/sbin:/usr/local/sbin:/usr/local/bin:$PATH"

log "=== llama.cpp installer (target: $DIR) ==="

# --- 0. toolchain checks ---
command -v git  >/dev/null 2>&1 || { log "ERROR: git not found"; exit 1; }
command -v cmake >/dev/null 2>&1 || { log "ERROR: cmake not found (install it: sudo pacman -S cmake)"; exit 1; }
command -v g++  >/dev/null 2>&1 || { log "ERROR: g++ not found"; exit 1; }

# --- 1. GPU vendor detection (mirrors the vLLM installer) ---
VENDOR=""
if command -v rocm-smi >/dev/null 2>&1 || [ -d /opt/rocm ]; then
  VENDOR="amd"
elif command -v nvidia-smi >/dev/null 2>&1; then
  VENDOR="nvidia"
else
  VENDOR="cpu"
fi
log "GPU vendor: $VENDOR"

# AMD arch list for the HIP build (both cards, deduped) — e.g. gfx1201 on the
# R9700/9070 box. rocminfo prints "Name: gfxXXXX" per GPU agent.
AMD_ARCHS="native"
if [ "$VENDOR" = "amd" ] && command -v rocminfo >/dev/null 2>&1; then
  ARCHS="$(rocminfo 2>/dev/null | grep -oE 'Name:\s+gfx[0-9a-f]+' | grep -oE 'gfx[0-9a-f]+' | sort -u | paste -sd ';' - || true)"
  [ -n "$ARCHS" ] && AMD_ARCHS="$ARCHS"
fi
[ "$VENDOR" = "amd" ] && log "HIP archs: $AMD_ARCHS"

if [ "$VENDOR" = "nvidia" ] && ! command -v nvcc >/dev/null 2>&1; then
  log "ERROR: NVIDIA GPU detected but nvcc (CUDA toolkit) is not on PATH."
  log "       Install the toolkit (e.g. sudo apt install nvidia-cuda-toolkit) and re-run,"
  log "       or use the ggml/llama.cpp docker image — the service card falls back to docker."
  exit 1
fi

# --- 2. clone or update the checkout ---
REPO="https://github.com/ggml-org/llama.cpp"
if [ -d "$DIR/.git" ]; then
  log "checkout exists — fetching latest release tag"
  git -C "$DIR" fetch --tags --depth 1 origin || log "WARNING: fetch failed (offline?) — building the current checkout"
else
  if [ -e "$DIR" ]; then
    log "ERROR: $DIR exists but is not a git checkout — remove it and re-run"
    exit 1
  fi
  log "latest release tag:"
  # Whole-line match only: grep -oE would also emit fragments of CI tags
  # like master-12b5900 (-> "b5900"), which sort above the real b-tags and
  # then fail rev-parse (see the update path below).
  TAG="$(git ls-remote --tags "$REPO" 'refs/tags/b[0-9]*' | awk -F/ '{print $2}' | grep -E '^b[0-9]+$' | sort -V | tail -1 || true)"
  if [ -n "$TAG" ]; then
    log "cloning $TAG (shallow)"
    git clone --depth 1 --branch "$TAG" "$REPO" "$DIR"
  else
    log "WARNING: could not resolve the latest tag — cloning master (shallow)"
    git clone --depth 1 "$REPO" "$DIR"
  fi
fi

# Update in place: if HEAD is not the newest tag, check it out + rebuild.
CUR="$(git -C "$DIR" describe --tags --always 2>/dev/null || true)"
# Whole-line match + version sort. The old `grep -oE 'b[0-9]+$' |
# sort -t b -k 2 -n` matched fragments of CI tags (master-<sha> -> "b764743"):
# numerically larger than any real b-tag, but not a real ref, so rev-parse
# failed and the script silently reported "already current" without ever
# advancing the checkout.
LATEST="$(git -C "$DIR" tag 2>/dev/null | grep -E '^b[0-9]+$' | sort -V | tail -1 || true)"
if [ -n "$LATEST" ] && [ "$CUR" != "$LATEST" ] && git -C "$DIR" rev-parse --verify -q "refs/tags/$LATEST" >/dev/null 2>&1; then
  log "updating $CUR -> $LATEST"
  git -C "$DIR" checkout -q "$LATEST"
  CUR="$LATEST"
else
  log "checkout at $CUR (already current)"
fi

# --- 3. configure + build ---
mkdir -p "$DIR/build"
# NOTE: keep these as an array — a quoted string here used to pass
# -DCMAKE_INSTALL_RPATH=\"/path\" WITH literal quote chars to cmake, which
# baked a useless RPATH into every binary (llama-server then died on
# libllama-server-impl.so unless LD_LIBRARY_PATH was set by hand).
FLAGS=(-DCMAKE_BUILD_TYPE=Release -DLLAMA_BUILD_TESTS=OFF "-DCMAKE_INSTALL_RPATH=$DIR/install/lib")
case "$VENDOR" in
  amd)    FLAGS+=(-DGGML_HIP=ON "-DHIP_HIPXX_ARCHITECTURES=$AMD_ARCHS") ;;
  nvidia) FLAGS+=(-DGGML_CUDA=ON) ;;
  cpu)    log "WARNING: no GPU vendor detected — building CPU-only" ;;
esac
log "cmake ${FLAGS[*]}"
cmake -S "$DIR" -B "$DIR/build" "${FLAGS[@]}"
log "building with -j$(nproc) (this takes a while)"
cmake --build "$DIR/build" -j"$(nproc)" --config Release

# --- 4. install prefix + symlinks ---
cmake --install "$DIR/build" --prefix "$DIR/install"
mkdir -p "$HOME/.local/bin"
LINKED=""
for b in llama-server llama-cli llama-bench llama-quantize; do
  if [ -x "$DIR/install/bin/$b" ]; then
    ln -sf "$DIR/install/bin/$b" "$HOME/.local/bin/$b"
    LINKED="$LINKED $b"
  fi
done
log "linked into ~/.local/bin:$LINKED"

# --- 5. version marker (filesystem-only detect reads this) ---
git -C "$DIR" describe --tags --always 2>/dev/null > "$DIR/.llama_cpp_version" || echo "$CUR" > "$DIR/.llama_cpp_version"
log "version marker: $(cat "$DIR/.llama_cpp_version")"

# --- 6. verify ---
# The installed binary's runtime path may be cleared by the toolchain; make
# sure the sibling lib dir is visible so --version/GPU checks actually run.
export LD_LIBRARY_PATH="$DIR/install/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
VERLINE="$("$DIR/install/bin/llama-server" --version 2>/dev/null | head -1 || true)"
if [ -n "$VERLINE" ]; then
  log "verify OK: $VERLINE"
else
  log "WARNING: llama-server --version produced no output — check the build log above"
fi
case "$VENDOR" in
  amd)
    # Modern llama-server --version no longer prints the backend list; check
    # for the built backend library instead.
    if ! ls "$DIR/install/lib" 2>/dev/null | grep -qi 'ggml-hip'; then
      log "WARNING: build has no ggml-hip library — GPU offload may be CPU-fallback only"
    fi
    ;;
  nvidia)
    if ! ls "$DIR/install/lib" 2>/dev/null | grep -qi 'ggml-cuda'; then
      log "WARNING: build has no ggml-cuda library — GPU offload may be CPU-fallback only"
    fi
    ;;
esac
log "=== llama.cpp install complete ==="
log "Next: open the manager, and 'Add service' -> backend llama.cpp -> pick a GGUF model. With two cards, the default layer split pipelines the model across both GPUs."
