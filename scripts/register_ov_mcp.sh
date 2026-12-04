#!/usr/bin/env bash
# Wire a chat harness into the SHARED OpenViking long-term memory.
# OpenViking exposes an MCP bridge at <ov-url>/mcp; every harness that speaks
# MCP (OpenCode, OpenClaw, OpenHands Canvas) gets the same tools, so they all
# read/write one memory. Idempotent; silently skips when OpenViking isn't
# installed on this machine.
kind="${1:?usage: register_ov_mcp.sh opencode|openclaw|openhands}"
CONF="$HOME/.openviking/ovcli.conf"
if [ ! -f "$CONF" ]; then
  echo "OpenViking not installed (~/.openviking/ovcli.conf missing) — skipping memory wiring."
  exit 0
fi
eval "$(python3 - "$CONF" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
print(f'OV_URL="{c.get("url", "http://127.0.0.1:1934")}/mcp"')
print(f'OV_KEY="{c.get("api_key") or c.get("root_api_key", "")}"')
print(f'OV_ACCT="{c.get("account", "j")}"')
print(f'OV_USER="{c.get("user", "j")}"')
PY
)"
if [ -z "$OV_KEY" ]; then
  echo "No OpenViking api_key in ovcli.conf — skipping memory wiring."
  exit 0
fi

case "$kind" in
  opencode)
    BIN="$(command -v opencode || echo "$HOME/.npm-global/bin/opencode")"
    if grep -q '"openviking"' "$HOME"/.config/opencode/opencode.json* 2>/dev/null; then
      echo "OpenViking memory already wired into OpenCode."
      exit 0
    fi
    "$BIN" mcp add openviking --url "$OV_URL" \
      --header "X-API-Key=$OV_KEY" --header "X-OpenViking-Account=$OV_ACCT" --header "X-OpenViking-User=$OV_USER" \
      >/dev/null 2>&1 \
      && echo "OpenViking memory wired into OpenCode (opencode mcp add; check: opencode mcp list)." \
      || echo "WARNING: 'opencode mcp add openviking' failed."
    ;;
  openclaw)
    BIN="$(command -v openclaw || echo "$HOME/.npm-global/bin/openclaw")"
    if grep -q '"openviking"' "$HOME/.openclaw/openclaw.json" 2>/dev/null; then
      echo "OpenViking memory already wired into OpenClaw."
      exit 0
    fi
    # --no-probe: probing needs the Gateway stopped; the bridge endpoint itself
    # is verified separately. Tools connect when a new conversation starts.
    "$BIN" mcp add openviking --url "$OV_URL" --transport streamable-http --no-probe \
      --header "X-API-Key=$OV_KEY" --header "X-OpenViking-Account=$OV_ACCT" --header "X-OpenViking-User=$OV_USER" \
      >/dev/null 2>&1 \
      && echo "OpenViking memory wired into OpenClaw (mcp.servers; tools appear in new chats)." \
      || echo "WARNING: 'openclaw mcp add openviking' failed."
    ;;
  openhands)
    # Canvas keeps MCP servers in its encrypted settings store — one manual add:
    echo "OpenHands Canvas: add OpenViking once in the UI (Customize > MCP Servers > Add custom server):"
    echo "  Server Type: SHTTP   URL: $OV_URL   Authentication: Header"
    echo "  Headers: X-API-Key=*** from ~/.openviking/ovcli.conf> / X-OpenViking-Account=$OV_ACCT / X-OpenViking-User=$OV_USER"
    ;;
  *) echo "unknown harness kind: $kind"; exit 1 ;;
esac
