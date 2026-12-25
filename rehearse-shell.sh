#!/usr/bin/env bash
# Dress-rehearse the Rust-shell cutover WITHOUT touching the main repo.
# Flow: build static UI + release shell -> stop the Next frontend unit ->
# run the Rust shell on :3000 -> verify -> restore on exit (Ctrl-C safe).
#
# Run it yourself when you want the rehearsal:  ./rehearse-shell.sh
# It prints the URL to click through, then restores vllm-manager-frontend.
set -euo pipefail
cd "$(dirname "$0")"

UNIT=vllm-manager-frontend
PORT="${SHELL_PORT:-3000}"

echo '[1/4] building static UI…'
(cd frontend && STATIC_EXPORT=1 npx next build >/dev/null && echo "  out/: $(find out -name '*.html' | wc -l) html, $(du -sh out | cut -f1)")

echo '[2/4] building release shell…'
cargo build --release 2>/dev/null
echo "  binary: $(du -h target/release/manager-server | cut -f1)"

echo "[3/4] swapping :$PORT (unit $UNIT -> Rust shell)…"
systemctl --user stop "$UNIT"
SHELL_PORT=$PORT BACKEND_ORIGIN=http://127.0.0.1:9000 STATIC_DIR=frontend/out \
  ./target/release/manager-server &
SHELL_PID=$!
restore() {
  kill "$SHELL_PID" 2>/dev/null || true
  wait "$SHELL_PID" 2>/dev/null || true
  systemctl --user start "$UNIT"
  sleep 1
  curl -s -o /dev/null -w '  restored: next-server on :%{remote_port} = %{http_code}\n' "http://127.0.0.1:$PORT/" || true
}
trap restore EXIT INT TERM
sleep 1
UI=$(curl -s -o /dev/null -w '%{http_code}' -m5 "http://127.0.0.1:$PORT/")
API=$(curl -s -o /dev/null -w '%{http_code}' -m5 "http://127.0.0.1:$PORT/api/health")
echo "[4/4] shell up: UI=$UI health=$API"
if [ "$UI" != 200 ] || [ "$API" != 200 ]; then
  echo '  ^^ something failed — restoring Next now.'
  exit 1
fi
RSS=$(ps -o rss= -p "$SHELL_PID" | awk '{printf "%.1f MB", $1/1024}')
echo
echo "Open http://127.0.0.1:$PORT/ and click through the dashboard."
echo "Shell RSS right now: $RSS  (next-server was ~70 MB). Ctrl-C restores Next."
read -r -p 'Rehearsal done? press Enter to restore Next… '
