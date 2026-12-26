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

# The trial unit is a template in the repo; render it against this checkout so
# the same script works on any machine. Re-rendered whenever it is missing or
# older than the template.
ensure_unit() {
  local t="$DIR/packaging/$RUST.service" u="$UDIR/$RUST.service"
  if [ -f "$t" ] && { [ ! -f "$u" ] || [ "$t" -nt "$u" ]; }; then
    mkdir -p "$UDIR"
    sed -e "s|@REPO@|$DIR|g" -e "s|@LIVE@|$LIVE|g" "$t" > "$u"
    systemctl --user daemon-reload
    echo "  installed trial unit: $u"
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

case "${1:-status}" in
  on)
    if [ ! -x "$DIR/target/release/manager" ]; then
      echo "no release binary — run: (cd $DIR && cargo build --release)"; exit 1
    fi
    if [ ! -f "$DIR/frontend/out/index.html" ]; then
      echo "no static UI — run: (cd $DIR/frontend && STATIC_EXPORT=1 npx next build)"; exit 1
    fi
    ensure_unit
    systemctl --user disable --now "$NEXT"
    systemctl --user enable "$RUST"
    systemctl --user start "$RUST"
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
    # next-server standalone ignores SIGTERM (stop-sigterm times out at 90s),
    # so the unit is usually left in "failed" — clear the badge before restart.
    systemctl --user reset-failed "$NEXT" 2>/dev/null
    systemctl --user enable --now "$NEXT"
    sleep 1.5
    echo "Next service restored (enabled, as shipped):"
    probe
    ;;
  status)
    printf 'rust=%s next=%s\n' "$(systemctl --user is-active "$RUST")" "$(systemctl --user is-active "$NEXT")"
    printf 'next enabled=%s\n' "$(systemctl --user is-enabled "$NEXT")"
    probe
    ;;
  *) echo "usage: $0 on|off|status"; exit 2 ;;
esac
