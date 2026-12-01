#!/usr/bin/env bash
# vllm-model-manager: install LM Studio + Beledarian's LM Studio Toolbox (agentic AI suite)
#
# Portable across Linux distros (Arch, Ubuntu, Fedora, CachyOS, …):
#   1. Detect an existing LM Studio install (lms CLI, AppImage, /opt, flatpak)
#   2. If missing: official one-liner (curl | bash), with AppImage fallback
#   3. Install/refresh the Beledarian Suite plugin via `lms clone`
#
# Idempotent: re-running updates in place instead of re-downloading.
#
# Usage: install_lmstudio.sh
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

LMS_HOME="$HOME/.lmstudio"
LMS_BIN="$LMS_HOME/bin/lms"
PLUGIN_REPO="beledarian/beledarians-lm-studio-tools"
PLUGIN_DIR="$HOME/beledarians-lm-studio-tools"

# --- 1. Find an existing LM Studio install (any common location) ---
find_lms() {
  # 1) on PATH
  local p
  p="$(command -v lms || true)"
  [ -n "$p" ] && { echo "$p"; return 0; }
  # 2) official CLI location (curl|bash installer)
  [ -x "$LMS_BIN" ] && { echo "$LMS_BIN"; return 0; }
  # 3) AppImage in common spots
  for cand in "$HOME/Applications/LM-Studio.AppImage" \
              "$HOME/Downloads/LM-Studio.AppImage" \
              "$HOME/LM-Studio.AppImage" \
              "/opt/LM Studio/LM-Studio.AppImage"; do
    [ -f "$cand" ] && { echo "$cand"; return 0; }
  done
  # 4) .deb install (Ubuntu/Debian/Mint)
  [ -d "/opt/LM Studio" ] && { echo "/opt/LM Studio"; return 0; }
  return 1
}

LMS="$(find_lms || true)"

if [ -n "$LMS" ]; then
  log "LM Studio already present: $LMS — skipping app install"
else
  log "Installing LM Studio via the official installer (curl | bash)…"
  if curl -fsSL https://lmstudio.ai/install.sh | bash; then
    LMS="$(find_lms || true)"
    [ -n "$LMS" ] || log "WARNING: official installer finished but no install found — continuing to the Beledarian Suite step"
  else
    log "Official installer failed — falling back to the AppImage download…"
    ARCH="$(uname -m)"
    case "$ARCH" in
      x86_64|amd64) ARCH=x64 ;;
      aarch64|arm64) ARCH=arm64 ;;
      *) ARCH=x64 ;;
    esac
    mkdir -p "$HOME/Applications"
    log "Downloading LM Studio AppImage (${ARCH})…"
    curl -fL "https://lmstudio.ai/download/latest/linux/${ARCH}?format=AppImage" \
      -o "$HOME/Applications/LM-Studio.AppImage"
    chmod +x "$HOME/Applications/LM-Studio.AppImage"
    LMS="$HOME/Applications/LM-Studio.AppImage"
  fi
fi

# --- 2. Beledarian Suite (agentic AI toolbox plugin) ---
# `lms clone` is the official install path and only needs the CLI, not the GUI.
LMSCLI="$(find_lms || true)"
if [ -z "$LMSCLI" ]; then
  log "ERROR: lms CLI not found after install — cannot install the Beledarian Suite"
  exit 1
fi
log "lms CLI: $LMSCLI ($("$LMSCLI" --version 2>/dev/null || true))"

if [ -d "$PLUGIN_DIR" ] && [ -f "$PLUGIN_DIR/manifest.json" ]; then
  if [ -d "$PLUGIN_DIR/.git" ]; then
    log "Beledarian Suite present (git checkout) — updating (git pull)…"
    git -C "$PLUGIN_DIR" pull || log "WARNING: git pull failed (continuing with the existing checkout)"
  else
    log "Beledarian Suite already present (not a git checkout) — leaving it as-is"
    log "Manual update if needed: rm -rf $PLUGIN_DIR && $LMSCLI clone $PLUGIN_REPO"
  fi
elif [ -d "$PLUGIN_DIR" ]; then
  log "WARNING: $PLUGIN_DIR exists but has no manifest.json — lms clone will refuse; leaving it alone"
else
  log "Installing the Beledarian Suite: lms clone $PLUGIN_REPO"
  "$LMSCLI" clone "$PLUGIN_REPO"
fi

# --- 3. Developer mode (per-request stats + advanced API surface) ---
# The manager's throughput card reads LM Studio's own developer-mode
# interfaces (lms ps --json + lms log stream --stats), and the native API
# response `stats` object requires developer mode. settings.json is at
# ~/.lmstudio/settings.json for the official installer and the AppImage on
# Linux; merge the key (never overwrite the user's other settings) and write
# atomically so a running LM Studio can't see a torn file.
SETTINGS="$LMS_HOME/settings.json"
log "Ensuring LM Studio developer mode is enabled ($SETTINGS)…"
python3 - "$SETTINGS" <<'PY'
import json, os, sys, tempfile

path = sys.argv[1]
data = {}
if os.path.exists(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except Exception:
        bak = path + ".bak-lms-install"
        try:
            os.replace(path, bak)
            print(f"  WARNING: could not parse {path} — moved it to {bak}")
        except OSError:
            data = {}
was_on = data.get("developerMode") is True
data["developerMode"] = True
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
with os.fdopen(fd, "w") as f:
    json.dump(data, f, indent=2)
os.replace(tmp, path)
print("  already enabled" if was_on else "  enabled (was off)")
PY

# --- 4. Metrics collector (per-request stats for the manager's card) ---
# Copies the collector to LM Studio's bin dir (stable path) and installs the
# systemd user service that streams `lms log stream --stats --json` into
# ~/.logs/lmstudio_requests.jsonl. Works whether the user runs LM Studio's
# GUI or headless llmster; the collector reconnects across restarts.
COLLECTOR_SRC="$(cd "$(dirname "$0")" && pwd)/lmstudio-metrics-collector.py"
COLLECTOR_HOME="$LMS_HOME/bin"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
if [ -f "$COLLECTOR_SRC" ]; then
  mkdir -p "$COLLECTOR_HOME"
  cp -f "$COLLECTOR_SRC" "$COLLECTOR_HOME/lmstudio-metrics-collector.py"
  PYTHON="$REPO/.venv/bin/python"
  [ -x "$PYTHON" ] || PYTHON="$(command -v python3 || echo /usr/bin/python3)"
  UNIT="$HOME/.config/systemd/user/lmstudio-metrics-collector.service"
  mkdir -p "$(dirname "$UNIT")"
  cat > "$UNIT" <<EOF
[Unit]
Description=LM Studio metrics collector (lms log stream --stats)
After=network.target

[Service]
Type=simple
ExecStart=$PYTHON $COLLECTOR_HOME/lmstudio-metrics-collector.py
Restart=always
RestartSec=10
Environment="PYTHONUNBUFFERED=1"

[Install]
WantedBy=default.target
EOF
  if systemctl --user daemon-reload 2>/dev/null \
     && systemctl --user enable --now lmstudio-metrics-collector 2>/dev/null; then
    log "Metrics collector installed and running (lmstudio-metrics-collector.service)"
  else
    log "WARNING: could not start lmstudio-metrics-collector via systemd — the manager will still show live state via lms ps; per-request stats need the collector (see $UNIT)"
  fi
else
  log "WARNING: $COLLECTOR_SRC not found — skipping the metrics collector"
fi

# --- 5. Verify ---
[ -f "$PLUGIN_DIR/manifest.json" ] || { log "ERROR: plugin manifest missing at $PLUGIN_DIR"; exit 1; }
REV="$(sed -n 's/.*"revision":[[:space:]]*\([0-9]*\).*/\1/p' "$PLUGIN_DIR/manifest.json" || true)"
log "Beledarian Suite installed: $PLUGIN_DIR (revision ${REV:-?})"

# --- 6. Hermes integration (chat via the Hermes web UI) ---
# Ensure Hermes is installed and the webapp is enabled, so the per-service chat
# buttons (which open a Hermes profile bound to the LM Studio model on :45987)
# work out of the box. Non-fatal: if Hermes is missing, warn and let the user
# install it from the Hermes card — the LM Studio install itself is complete.
# The installer may put hermes on a PATH entry this shell does not have yet.
export PATH="$HOME/.local/bin:$HOME/.hermes/bin:$HOME/.hermes/hermes-agent/.hermes/bin:$PATH"
HERMES_BIN="$(command -v hermes || true)"
if [ -n "$HERMES_BIN" ]; then
  log "Enabling the Hermes webapp (browser UI) for the chat integration…"
  if "$HERMES_BIN" config set webapp.enabled true; then
    log "Hermes webapp enabled — the LM Studio chat buttons open a Hermes profile bound to the LM Studio model."
  else
    log "WARNING: could not enable the Hermes webapp (continuing)"
  fi
else
  log "WARNING: Hermes Agent is not installed — the LM Studio chat integration (per-service chat buttons) needs it. Install it from the Hermes card."
fi

log "Done — restart LM Studio to load the plugin (or serve headless via the lms server)."
