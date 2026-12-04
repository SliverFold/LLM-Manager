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
    # Agent Canvas keeps MCP servers in its settings store, but it is a plain
    # REST API: agent-server (default :18000) with X-Session-API-Key auth.
    # Key file + endpoints are documented by agent-canvas's own bundled
    # 'agent-canvas-environment' skill. $2 = extra retry minutes for callers
    # that fire this while Canvas is still booting (first uvx run downloads).
    wait_min="${2:-0}"
    python3 - "$OV_URL" "$OV_KEY" "$OV_ACCT" "$OV_USER" "$wait_min" <<'PY'
import json, sys, time, urllib.error, urllib.request
url, key, acct, user, wait_min = sys.argv[1:6]
base = 'http://127.0.0.1:18000'
keyfile = __import__('os').path.expanduser('~/.openhands/agent-canvas/api-key.txt')
server = {'transport': 'streamable-http', 'url': url, 'headers': {
    'X-API-Key': key, 'X-OpenViking-Account': acct, 'X-OpenViking-User': user}}
deadline = time.time() + int(wait_min) * 60
while True:
    sess = ''
    try:
        sess = open(keyfile).read().strip()
        req = urllib.request.Request(f'{base}/api/settings/mcp/openviking',
                                     data=json.dumps(server).encode(), method='POST',
                                     headers={'Content-Type': 'application/json',
                                              'X-Session-API-Key': sess})
        with urllib.request.urlopen(req, timeout=10) as r:
            print('OpenViking memory wired into Agent Canvas (settings.mcp_config).')
            break
    except urllib.error.HTTPError as e:
        if e.code == 409:
            print('OpenViking memory already wired into Agent Canvas.')
        elif e.code in (401, 403):
            print('WARNING: Agent Canvas rejected the session key — not wired.')
        else:
            print(f'WARNING: Agent Canvas settings API returned {e.code}.')
        break
    except Exception:
        if time.time() >= deadline:
            print('Agent Canvas not reachable on :18000 — will retry at next launch.')
            break
        time.sleep(15)
PY
    ;;
  *) echo "unknown harness kind: $kind"; exit 1 ;;
esac
