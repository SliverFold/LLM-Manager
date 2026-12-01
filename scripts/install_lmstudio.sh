#!/usr/bin/env bash
# vllm-model-manager: install LM Studio + the OpenViking MCP bridge (agentic tools)
#
# Portable across Linux distros (Arch, Ubuntu, Fedora, CachyOS, …):
#   1. Detect an existing LM Studio install (lms CLI, AppImage, /opt, flatpak)
#   2. If missing: official one-liner (curl | bash), with AppImage fallback
#   3. Register OpenViking (Hermes' memory) as an MCP server in mcp.json —
#      the agentic tools the LM Studio models get (replaces the old
#      Beledarian Suite plugin, which this script now removes)
#   4. Enable developer mode + install the metrics collector
#
# Idempotent: re-running updates in place instead of re-downloading.
#
# Usage: install_lmstudio.sh
set -euo pipefail
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }

LMS_HOME="$HOME/.lmstudio"
LMS_BIN="$LMS_HOME/bin/lms"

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
    [ -n "$LMS" ] || log "WARNING: official installer finished but no install found — continuing to the OpenViking bridge step"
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

# --- 2. OpenViking MCP bridge (agentic tools for the LM Studio models) ---
# The Beledarian Suite plugin used to give LM Studio its tools + a static
# .md memory. That is now Hermes' OpenViking memory, exposed over MCP: the
# loaded model gets the same find/read/remember toolset the Hermes profiles
# use (27 tools, including MCP proxying to any other server registered in
# OpenViking). The model must support tool calling; the chat UI lists the
# available tools per model.
#
# LM Studio reads MCP servers from ~/.lmstudio/mcp.json (Cursor notation,
# HTTP transport) — in-app: Program tab > Install > Edit mcp.json.
# Auth in trusted mode: X-API-Key + X-OpenViking-Account/-User headers.
OVCLI_CONF="$HOME/.openviking/ovcli.conf"
MCP_JSON="$LMS_HOME/mcp.json"
TRASH="$HOME/.local/share/Trash/files"

# Remove the legacy Beledarian Suite if a previous install left it (the
# installed plugin and the `lms clone` source checkout) — moved to Trash,
# not deleted.
for old in "$LMS_HOME/extensions/plugins/beledarian" \
           "$HOME/beledarians-lm-studio-tools"; do
  if [ -d "$old" ]; then
    mkdir -p "$TRASH"
    base="$(basename "$old")"
    mv "$old" "$TRASH/${base}-$(date +%Y%m%d-%H%M%S)" \
      && log "Removed legacy Beledarian Suite path ($old) — moved to Trash"
  fi
done

if [ -f "$OVCLI_CONF" ]; then
  log "Registering OpenViking as an MCP server ($MCP_JSON)…"
  python3 - "$MCP_JSON" "$OVCLI_CONF" <<'PY'
import json, os, sys, tempfile

mcp_path, cli_conf = sys.argv[1], sys.argv[2]
with open(cli_conf) as f:
    ov = json.load(f)
url = (ov.get("url") or "http://127.0.0.1:1934").rstrip("/")
key = ov.get("api_key") or ov.get("root_api_key")
account = ov.get("account") or os.environ.get("USER", "default")
user = ov.get("user") or os.environ.get("USER", "default")
if not key:
    raise SystemExit("ERROR: no api_key/root_api_key in " + cli_conf)

data = {"mcpServers": {}}
if os.path.exists(mcp_path):
    try:
        with open(mcp_path) as f:
            data = json.load(f)
    except Exception:
        pass
data.setdefault("mcpServers", {})["openviking"] = {
    "url": url + "/mcp",
    "headers": {
        "X-API-Key": key,
        "X-OpenViking-Account": account,
        "X-OpenViking-User": user,
    },
}
d = os.path.dirname(mcp_path) or "."
os.makedirs(d, exist_ok=True)
fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
with os.fdopen(fd, "w") as f:
    json.dump(data, f, indent=2)
os.replace(tmp, mcp_path)
print("  openviking registered:", url + "/mcp (account " + account + ", user " + user + ")")
PY
else
  log "WARNING: OpenViking not found ($OVCLI_CONF missing) — skipping the MCP bridge. Install OpenViking (scripts/install_openviking.sh) and re-run this script so the models get their tools."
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
# ~/logs/lmstudio_requests.jsonl. Works whether the user runs LM Studio's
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
if [ -f "$OVCLI_CONF" ]; then
  python3 - "$MCP_JSON" <<'PY' || { echo "ERROR: openviking MCP entry missing after write"; exit 1; }
import json, sys
data = json.load(open(sys.argv[1]))
assert "openviking" in data.get("mcpServers", {}), "no openviking entry"
print("  mcp.json OK:", data["mcpServers"]["openviking"]["url"])
PY
else
  log "WARNING: MCP bridge skipped (no OpenViking) — verify skipped"
fi
if python3 -c "import json,sys; sys.exit(0 if json.load(open('$LMS_HOME/settings.json')).get('developerMode') is True else 1)" 2>/dev/null; then
  log "developer mode: on"
else
  log "WARNING: developerMode not set in $LMS_HOME/settings.json"
fi
[ -f "$HOME/.config/systemd/user/lmstudio-metrics-collector.service" ] \
  && log "metrics collector: unit installed" \
  || log "WARNING: metrics collector unit missing"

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

log "Done — restart LM Studio to load the MCP server (or serve headless via the lms server)."
