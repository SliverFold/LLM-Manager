#!/usr/bin/env bash
# Flip the dashboard's FRONTEND leg between the live Next service and the Rust
# shell running out of this folder. The Flask backend (:9000) is untouched
# either way, so the worst case is a reload of the page.
#
#   ./rust-live.sh on      # Rust shell on :3000  (Next stopped + disabled)
#   ./rust-live.sh off     # Next service back, enabled, as it shipped
#   ./rust-live.sh status  # who owns :3000 right now
#
set -uo pipefail
RUST=llm-manager-rust
NEXT=vllm-manager-frontend
PORT="${SHELL_PORT:-3000}"
DIR="$(cd "$(dirname "$0")" && pwd)"
LIVE="${LIVE_REPO:-$HOME/LLM-Manager}"
UDIR="$HOME/.config/systemd/user"

# The config tree the live backend actually writes. The shell's Phase D
# read-only GETs answer out of it, so a shell pointed at a different tree would
# show an empty card list — a wrong answer, which is worse than a relay.
backend_config_dir() {
  systemctl --user show vllm-manager-backend -p Environment --value 2>/dev/null \
    | tr ' ' '\n' | sed -n 's/^LLM_MANAGER_CONFIG_DIR=//p' | head -1
}

# The trial unit is a template in the repo; render it against this checkout so
# the same script works on any machine. Re-rendered whenever it is missing,
# older than the template, or the backend's config tree moved since.
ensure_unit() {
  local t="$DIR/packaging/$RUST.service" u="$UDIR/$RUST.service"
  local cfg installed
  cfg="$(backend_config_dir)"
  installed=$(sed -n 's/^Environment=LLM_MANAGER_CONFIG_DIR=//p' "$u" 2>/dev/null | head -1)
  if [ -f "$t" ] && { [ ! -f "$u" ] || [ "$t" -nt "$u" ] || [ "$installed" != "$cfg" ]; }; then
    mkdir -p "$UDIR"
    sed -e "s|@REPO@|$DIR|g" -e "s|@LIVE@|$LIVE|g" -e "s|@CONFIG_DIR@|$cfg|g" "$t" > "$u"
    systemctl --user daemon-reload
    echo "  installed trial unit: $u (config tree: ${cfg:-<none — read-only GETs relay>})"
  fi
}

holder() {
  ss -ltnp 2>/dev/null | awk -v p=":$PORT" '$4 ~ p"$" {print $6}' | head -1
}
probe() {
  local ui api
  ui=$(curl -s -o /dev/null -w '%{http_code}' -m 5 "http://127.0.0.1:$PORT/")
  api=$(curl -s -o /dev/null -w '%{http_code}' -m 5 "http://127.0.0.1:$PORT/api/services")
  printf '  :%s UI=%s  /api/services=%s  holder=%s\n' "$PORT" "$ui" "$api" "$(holder)"
}

# F.1c ledger ownership: with the Rust shell on, the shell's own poller grows
# totals.json/power_usage.json and the backend's poller must stand down; the
# shared security.env carries the flag for BOTH units. add/drop flips it and
# restarts the backend ONLY when the file actually changed (a backend restart
# can interrupt an install/training job). 'drop' removes any value, marked or
# not: without the shell running, a shell-owned flag would freeze the ledger.
LIVE_SEC="$LIVE/config/security.env"
LIVE_MARK='# rust-live: the Rust shell owns the totals ledger'
set_ledger_flag() {
  local mode="$1" f="$LIVE_SEC" tmp changed=0
  if [ "$mode" = add ]; then
    if [ -f "$f" ] && grep -q '^MANAGER_LEDGER_OWNER=' "$f"; then return 0; fi
    tmp="$f.tmp.$$"
    { [ -f "$f" ] && cat "$f"
      echo "$LIVE_MARK"
      echo 'MANAGER_LEDGER_OWNER=shell'; } >"$tmp"
    chmod 600 "$tmp" 2>/dev/null || true
    mv "$tmp" "$f"
    changed=1
  else
    [ -f "$f" ] || return 0
    grep -q '^MANAGER_LEDGER_OWNER=' "$f" || return 0
    tmp="$f.tmp.$$"
    grep -v -e '^MANAGER_LEDGER_OWNER=' -e "^$LIVE_MARK\$" "$f" >"$tmp" || true
    chmod 600 "$tmp" 2>/dev/null || true
    mv "$tmp" "$f"
    changed=1
  fi
  if [ "$changed" = 1 ]; then
    if [ "$mode" = add ]; then
      echo "  ledger flag added (shell owns totals) — restarting the backend so its poller stands down."
    else
      echo "  ledger flag dropped (Python owns totals) — restarting the backend so its poller resumes."
    fi
    systemctl --user restart vllm-manager-backend || true
  fi
  return 0
}

case "${1:-status}" in
  on)
    if [ ! -x "$DIR/target/release/manager" ]; then
      echo "no release binary — run: (cd $DIR && cargo build --release)"; exit 1
    fi
    if [ ! -f "$DIR/frontend/out/index.html" ]; then
      echo "no static UI — run: (cd $DIR/frontend && STATIC_EXPORT=1 bash build.sh)"; exit 1
    fi
    ensure_unit
    set_ledger_flag add
    systemctl --user disable --now "$NEXT"
    systemctl --user enable "$RUST"
    # restart, not start: the unit is usually ALREADY running from a previous
    # `on`, and `start` is then a no-op — the freshly built binary and the
    # re-rendered env (LLM_MANAGER_CONFIG_DIR etc.) would sit on disk while the
    # old process kept answering. `restart` starts it if it was down.
    systemctl --user restart "$RUST"
    sleep 1.5
    echo "Rust shell (from ~/LLM-Manager-rs):"
    probe
    if [ "$(systemctl --user is-active "$RUST")" != active ]; then
      echo "  ^^ failed — putting Next back."
      systemctl --user start "$NEXT"; probe; exit 1
    fi
    echo "Roll back any time:  $0 off"
    ;;
  off)
    systemctl --user disable --now "$RUST" 2>/dev/null
    set_ledger_flag drop
    # next-server standalone ignores SIGTERM (stop-sigterm times out at 90s),
    # so the unit is usually left in "failed" — clear the badge before restart.
    systemctl --user reset-failed "$NEXT" 2>/dev/null
    systemctl --user enable --now "$NEXT"
    sleep 1.5
    echo "Next service restored (enabled, as shipped):"
    probe
    ;;
  status)
    for u in "$RUST" "$NEXT" vllm-manager-backend; do
      printf '%-22s active=%-8s enabled=%s\n' "$u" \
        "$(systemctl --user is-active "$u" 2>/dev/null)" "$(systemctl --user is-enabled "$u" 2>/dev/null)"
    done
    probe
    printf 'serve: %s\n' "$(tailscale serve status 2>/dev/null | grep -E "https://|127.0.0.1:$PORT" | tr '\n' ' ')"
    ;;
  verify)
    # Read-only: is the phone's path (Tailscale Serve -> shell -> backend) armed
    # and working? Never restarts or writes anything. Safe to run any time.
    fails=0
    tok=$(sed -n 's/^MANAGER_TOKEN=//p' "$LIVE/config/security.env" 2>/dev/null | head -1 | tr -d '"')
    # The Serve entry that actually proxies to OUR port (a box may serve 19443/8443/9443).
    pub=$(tailscale serve status 2>/dev/null | awk -v p="127.0.0.1:$PORT" \
          '/^https:\/\//{u=$1} $0 ~ ("proxy http://" p) {print u; exit}')
    pubhost=${pub#https://}; pubhost=${pubhost%% *}      # host:port
    puborigin="https://${pubhost%%:*}"                   # Origin has no port
    want() { # label expected actual
      if [ "$2" = "$3" ]; then printf '  ok    %-46s %s\n' "$1" "$3"
      else printf '  FAIL  %-46s %s (want %s)\n' "$1" "$3" "$2"; fails=$((fails+1)); fi; }
    for u in "$RUST" vllm-manager-backend; do
      want "$u active" active "$(systemctl --user is-active "$u" 2>/dev/null)"
    done
    want "$RUST enabled-at-boot" enabled "$(systemctl --user is-enabled "$RUST" 2>/dev/null)"
    # Phase D: the shell answers read-only GETs from the backend's config tree.
    # If the trial unit's LLM_MANAGER_CONFIG_DIR drifted from the backend's (or
    # is missing because the unit predates Phase D), those answers are wrong —
    # re-render with `$0 on` (a restart of the shell only).
    bcfg=$(backend_config_dir)
    scfg=$(sed -n 's/^Environment=LLM_MANAGER_CONFIG_DIR=//p' "$UDIR/$RUST.service" 2>/dev/null | head -1)
    want "shell config tree == backend's" "${bcfg:-<none>}" "${scfg:-<none>}"
    # Same rule for the version footer and the updater's git probes: the shell
    # must read VERSION/BUILD_STAMP from the repo the BACKEND runs from, or it
    # answers about the port clone (which is how :3000 came to report 0.5.633
    # while the install beside it was 0.5.634).
    brepo=$(systemctl --user show vllm-manager-backend -p ExecStart --value 2>/dev/null \
      | tr ' ' '\n' | sed -n 's|^\(/.*\)/app\.py$|\1|p' | head -1)
    [ -z "$brepo" ] && brepo=$(readlink -f "$(dirname "$(systemctl --user show vllm-manager-backend -p EXEC_STARTPATHS --value 2>/dev/null | tr ' ' '\n' | grep -m1 'app\.py$')")" 2>/dev/null)
    srepo=$(sed -n 's/^Environment=MANAGER_REPO_DIR=//p' "$UDIR/$RUST.service" 2>/dev/null | head -1)
    want "shell repo dir == backend's repo" "${brepo:-<unknown>}" "${srepo:-<none>}"
    printf '  shell answers locally: %s\n' \
      "$(curl -s -m 5 "http://127.0.0.1:$PORT/.shell/info" 2>/dev/null | sed -n 's/.*"answered_by_rust":\[\(.*\)\].*/\1/p' | tr -d '"' | tr ',' ' ')"
    code=$(curl -s -o /dev/null -w '%{http_code}' -m 8 "$pub/api/auth/status" 2>/dev/null)
    want "serve $pub/api/auth/status" 200 "$code"
    # LAN socket, unpaired then paired. What "paired" can buy depends on whether
    # a network password EXISTS: /api/auth/status answers token_set, and with no
    # password the gate refuses every non-local caller outright ("This Manager
    # has no network password set, so it only serves localhost") — a token guess
    # cannot open it, so the paired probe must expect 403 too.
    tset=$(curl -s -m 5 "http://127.0.0.1:$PORT/api/auth/status" 2>/dev/null \
      | sed -n 's/.*"token_set":\(true\|false\).*/\1/p')
    paired_want=403
    [ "$tset" = "true" ] && paired_want=200
    [ "$tset" = "true" ] || echo "  note  no network password set: remote callers are refused by design"
    lan=$(ip -4 -o addr show scope global 2>/dev/null | awk '$2!~/^(tailscale|proton|wg|tun|docker|br)/{print $4}' | cut -d/ -f1 | head -1)
    if [ -n "$lan" ]; then
      want "LAN :$PORT unpaired /api/services" 403 "$(curl -s -o /dev/null -w '%{http_code}' -m 8 "http://$lan:$PORT/api/services")"
      want "LAN :$PORT unpaired /api/peers" 403 "$(curl -s -o /dev/null -w '%{http_code}' -m 8 "http://$lan:$PORT/api/peers")"
      want "LAN :$PORT unpaired /api/installer/status" 403 "$(curl -s -o /dev/null -w '%{http_code}' -m 8 "http://$lan:$PORT/api/installer/status")"
      want "LAN :$PORT +token /api/services" "$paired_want" "$(curl -s -o /dev/null -w '%{http_code}' -m 8 -H "X-Manager-Token: $tok" "http://$lan:$PORT/api/services")"
    fi
    # Serve-shaped calls: loopback peer (owner browser) and a tailnet peer
    if [ -z "$pub" ]; then echo "  FAIL  no Tailscale Serve entry proxies 127.0.0.1:$PORT"; fails=$((fails+1));
    else
    shape=(-H "Host: $pubhost" -H "Origin: $puborigin" -H "Sec-Fetch-Mode: navigate" -H "Sec-Fetch-Site: same-origin")
    want "serve shape, loopback peer" 200 "$(curl -s -o /dev/null -w '%{http_code}' -m 8 "${shape[@]}" "http://127.0.0.1:$PORT/api/services")"
    want "serve shape, tailnet peer unpaired" 403 "$(curl -s -o /dev/null -w '%{http_code}' -m 8 "${shape[@]}" -H "X-Forwarded-For: 100.64.9.9" "http://127.0.0.1:$PORT/api/services")"
    want "serve shape, tailnet peer +token" "$paired_want" "$(curl -s -o /dev/null -w '%{http_code}' -m 8 "${shape[@]}" -H "X-Forwarded-For: 100.64.9.9" -H "X-Manager-Token: $tok" "http://127.0.0.1:$PORT/api/services")"
    fi
    # static build and binary are not older than the running unit's expectations
    [ -f "$DIR/frontend/out/index.html" ] && printf '  ok    static build: %s\n' "$(date -r "$DIR/frontend/out/index.html" '+%F %T')"
    printf '  shell binary: %s (%s)\n' "$DIR/target/release/manager" "$(date -r "$DIR/target/release/manager" '+%F %T' 2>/dev/null)"
    if [ "$fails" = 0 ]; then echo "VERIFY: PASS — the phone path is armed and answering"; else echo "VERIFY: $fails FAIL — see above"; fi
    exit "$fails"
    ;;
  *) echo "usage: $0 on|off|status|verify"; exit 2 ;;
esac
