#!/usr/bin/env bash
# LLM Model Manager — first-run installer
# Run once on a fresh machine (e.g. after a wipe): installs the Python venv,
# builds the frontend, and installs + starts the systemd user services.
# Usage: ./setup.sh
set -euo pipefail
cd "$(dirname "$0")"
REPO="$(pwd)"

echo "[1/4] Python venv + dependencies"
if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt

echo "[2/4] Frontend build (Next.js standalone)"
cd frontend
npm install
# build.sh = the build AND the static/public copy into the standalone tree
npm run build
cd "$REPO"

echo "[3/4] systemd user units"
mkdir -p "$HOME/.config/systemd/user"
# ONE shared config tree (same directory the AppImage uses): seed it from the
# repo's config/ once, then both Manager variants live on it and the repo's
# config/ becomes inert legacy data.
CFGDIR="$HOME/.local/share/llm-manager/config"
if [ ! -f "$CFGDIR/services.json" ] && [ -f config/services.json ]; then
  mkdir -p "$CFGDIR"
  cp -a -n config/. "$CFGDIR/"
  echo "Seeded the shared config tree: $CFGDIR"
fi
sed -e "s|@REPO@|$REPO|g" -e "s|@CFGDIR@|$CFGDIR|g" vllm-manager-backend.service.user > "$HOME/.config/systemd/user/vllm-manager-backend.service"
# MANAGER_SHELL=1 (+ built Rust binary + static export) installs the Rust
# shell as the SAME unit name; the Next unit stays the default and the
# rollback is one re-run without the flag.
if [ "${MANAGER_SHELL:-0}" = 1 ] && [ -x "$REPO/target/release/manager" ] && [ -d "$REPO/frontend/out" ]; then
  echo "Frontend unit: Rust shell (MANAGER_SHELL=1)"
  sed "s|@REPO@|$REPO|g" vllm-manager-frontend-shell.service.user > "$HOME/.config/systemd/user/vllm-manager-frontend.service"
else
  sed "s|@REPO@|$REPO|g" vllm-manager-frontend.service.user > "$HOME/.config/systemd/user/vllm-manager-frontend.service"
fi
systemctl --user daemon-reload

echo "[4/4] Enable + start services"
systemctl --user enable --now vllm-manager-backend.service vllm-manager-frontend.service
# Keep the services running after logout (user units stop at logout by default)
loginctl enable-linger 2>/dev/null || true

echo
echo "Done. UI: http://127.0.0.1:3000  (backend :9000)"
echo "Check with: systemctl --user status vllm-manager-frontend"
