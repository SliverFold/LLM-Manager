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

URL="https://ollama.com/download/ollama-linux-amd64.tgz"
TARBALL="$(mktemp -d)/ollama-linux-amd64.tgz"
trap 'rm -rf "$(dirname "$TARBALL")"' EXIT

# --- update gate: skip the ~1 GB download when we're already on the latest ---
# ollama.com 307s to the real asset; following the redirect chain gives the
# release tag. Compare against any installed ollama (target dir first, then
# PATH) and do nothing when they match.
EXISTING=""
for cand in "$DIR/bin/ollama" "$HOME/.local/bin/ollama" "$(command -v ollama || true)"; do
  [ -n "$cand" ] && [ -x "$cand" ] && { EXISTING="$cand"; break; }
done
if [ -n "$EXISTING" ]; then
  CURV="$("$EXISTING" -v 2>&1 | grep -oE '[0-9]+\.[0-9]+\.[0-9]+[0-9a-zA-Z.-]*' | head -1 || true)"
  # '|| true' is load-bearing: with pipefail a transient curl failure (proxy
  # 404s, TLS blips) here used to abort the whole script silently before any
  # log line — an empty LATEST_TAG just falls through to the normal download.
  LATEST_TAG="$(curl -fsIL --max-time 25 "$URL" 2>/dev/null | tr -d '\r' | awk 'tolower($1)=="location:"{last=$2} END{print last}' | sed -E 's#.*/releases/download/([^/]+)/.*#\1#' || true)"
  if [ -n "$CURV" ] && [ -n "$LATEST_TAG" ] && [ "v$CURV" = "$LATEST_TAG" ]; then
    log "ollama $CURV already the latest release ($LATEST_TAG) — nothing to install"
    mkdir -p "$DIR"
    echo "ollama version is $CURV" > "$DIR/.version"
    [ -e "$HOME/.local/bin/ollama" ] || ln -sf "$EXISTING" "$HOME/.local/bin/ollama"
    exit 0
  fi
  log "ollama $CURV installed, latest $LATEST_TAG — updating"
fi

log "downloading $URL (latest release, ~1 GB with the ROCm+CUDA libs)"
curl -fSL --retry 3 -o "$TARBALL" "$URL"

log "extracting into $DIR"
mkdir -p "$DIR"
tar -xzf "$TARBALL" -C "$DIR"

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
