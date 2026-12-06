#!/usr/bin/env bash
# LLM-Manager: install Ollama (latest linux-amd64 release, vendor-agnostic).
#
# The official ollama-linux-amd64.tgz bundles the runtime libraries for BOTH
# GPU vendors (ROCm for AMD, CUDA for NVIDIA) and auto-selects at serve time,
# so one installer covers both.
#
# Deliberately NO systemd service is created: the manager's service card owns
# the server lifecycle (`ollama serve` on the fixed port 11434).
#
# Idempotent: re-run = re-download the latest release + re-extract in place.
# The install lands in ~/ollama (override: 1st arg) with the official layout:
#   ~/ollama/bin/ollama   the CLI/server
#   ~/ollama/lib/ollama/  runtime libs (found relative to the binary)
# and symlinks ollama into ~/.local/bin (the manager finds it via the
# augmented PATH). Pulled models live in ~/.ollama — never touched here.

set -euo pipefail

log() { echo "[$(date '+%H:%M:%S')] $*"; }

# --- args: optional install dir ---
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
[ -n "$DIR" ] || DIR="$HOME/ollama"

# --- PATH hardening: the manager job runs with a minimal PATH ---
export PATH="$HOME/.local/bin:/usr/sbin:/usr/local/sbin:/usr/local/bin:$PATH"

log "=== Ollama installer (target: $DIR) ==="

command -v curl >/dev/null 2>&1 || { log "ERROR: curl not found"; exit 1; }
command -v tar  >/dev/null 2>&1 || { log "ERROR: tar not found"; exit 1; }

# As of v0.40.x ollama publishes Linux assets as .tar.zst and splits the ROCm
# libraries into their own tarball. ollama.com's legacy
# /download/ollama-linux-amd64.tgz redirect still points at the long-deleted
# .tgz and 404s on GitHub — even the vendor URL is broken, so resolve the tag
# from GitHub's /releases/latest redirect (plain 302, no API/auth, not
# rate-limited) and fetch the real assets.
BASE_REPO="https://github.com/ollama/ollama"
TAG="$(curl -sI --max-time 25 "$BASE_REPO/releases/latest" 2>/dev/null | tr -d '\r' | awk 'tolower($1)=="location:"{last=$2} END{print last}' | sed -E 's#.*/tag/##' || true)"

command -v zstd >/dev/null 2>&1 || { log "ERROR: zstd not found — needed to unpack ollama's .tar.zst assets"; exit 1; }

# --- update gate: skip the download when we're already on the latest ---
EXISTING=""
for cand in "$DIR/bin/ollama" "$HOME/.local/bin/ollama" "$(command -v ollama || true)"; do
  [ -n "$cand" ] && [ -x "$cand" ] && { EXISTING="$cand"; break; }
done
if [ -n "$EXISTING" ]; then
  CURV="$("$EXISTING" -v 2>&1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+[0-9a-zA-Z.-]*' | head -1 || true)"
  if [ -n "$CURV" ] && [ -n "$TAG" ] && [ "v$CURV" = "$TAG" ]; then
    log "ollama $CURV already the latest release ($TAG) — nothing to install"
    mkdir -p "$DIR"
    echo "ollama version is $CURV" > "$DIR/.version"
    [ -e "$HOME/.local/bin/ollama" ] || ln -sf "$EXISTING" "$HOME/.local/bin/ollama"
    exit 0
  fi
  [ -n "$TAG" ] && log "ollama $CURV installed, latest $TAG — updating"
fi
[ -n "$TAG" ] || { log "ERROR: cannot resolve latest ollama release tag"; exit 1; }

TMPD="$(mktemp -d)"
trap 'rm -rf "$TMPD"' EXIT

log "downloading ollama $TAG (ollama-linux-amd64.tar.zst)"
curl -fSL --retry 3 -o "$TMPD/base.tar.zst" \
  "$BASE_REPO/releases/download/$TAG/ollama-linux-amd64.tar.zst"
mkdir -p "$DIR"
tar --zstd -xf "$TMPD/base.tar.zst" -C "$DIR"

# ROCm runtime libs (this host is AMD) — best effort: note, don't fail, if the
# asset is missing for this tag; CPU inference still works without them.
if curl -fSL --retry 3 -o "$TMPD/rocm.tar.zst" \
     "$BASE_REPO/releases/download/$TAG/ollama-linux-amd64-rocm.tar.zst"; then
  tar --zstd -xf "$TMPD/rocm.tar.zst" -C "$DIR"
  log "ROCm libs unpacked"
else
  log "NOTE: ROCm asset unavailable for $TAG — GPU inference libs may be missing"
fi

# The official layout is bin/ + lib/ at the tgz top level; be defensive about
# a wrapper directory by locating the binary.
BIN=""
if [ -x "$DIR/bin/ollama" ]; then
  BIN="$DIR/bin/ollama"
else
  BIN="$(find "$DIR" -maxdepth 3 -type f -name ollama -perm -u+x 2>/dev/null | head -1 || true)"
fi
if [ -z "$BIN" ]; then
  log "ERROR: no ollama binary found after extraction — unexpected tarball layout"
  exit 1
fi
log "binary: $BIN"

mkdir -p "$HOME/.local/bin"
ln -sf "$BIN" "$HOME/.local/bin/ollama"
log "linked ~/.local/bin/ollama -> $BIN"

# --- verify + version marker (filesystem-only detect reads this) ---
VEROUT="$("$BIN" -v 2>/dev/null || true)"
if [ -n "$VEROUT" ]; then
  echo "$VEROUT" > "$DIR/.version"
  log "verify OK: $(head -1 "$DIR/.version")"
else
  log "WARNING: ollama -v produced no output"
fi

log "=== Ollama install complete (no system service created) ==="
log "Next: open the manager, and 'Add service' -> backend Ollama -> pick a model (or leave it blank to start the bare server). The card starts/stops 'ollama serve' on port 11434."
