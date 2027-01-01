#!/usr/bin/env bash
# Build the RUST SHELL preview artifacts: a Linux AppImage and a Windows zip.
#
# WHAT THIS IS: the Rust `manager` binary is the dashboard SHELL — it serves
# the static export and relays /api (+ WS) to a running LLM-Manager backend
# (BACKEND_ORIGIN, default http://127.0.0.1:9000). These are PREVIEW
# artifacts for the rust-port branch; the Python installers on the release
# page remain the product. Do not attach these to a stable v* release.
#
# Inputs (must already be current):
#   target/release/manager                          -> Linux binary
#   target/x86_64-pc-windows-gnu/release/manager.exe -> Windows binary
#   frontend/out                                    -> static export
# The script never rebuilds the frontend: frontend/out is the exact export
# the live shell serves, and rebuilding via frontend/build.sh would restart
# the running :3000 unit.
set -euo pipefail

cd "$(dirname "$0")/.."
REPO="$PWD"
OUT="$REPO/dist-preview"
CACHE="${APPIMAGE_CACHE:-$HOME/.cache/llm-manager-appimage}"
REV="$(git rev-parse --short HEAD)"
mkdir -p "$OUT"

fail() { echo "FAILED: $*" >&2; exit 1; }
[ -x target/release/manager ] || fail "run 'cargo build --release' first"
[ -d frontend/out ] || fail "frontend/out missing"

# ---- Linux AppImage -------------------------------------------------------
APPDIR="$OUT/AppDir-rust-shell"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/llm-manager/static"
cp target/release/manager "$APPDIR/usr/bin/manager"
cp -r frontend/out/. "$APPDIR/usr/share/llm-manager/static/"

cat > "$APPDIR/AppRun" <<EOF
#!/bin/sh
# LLM-Manager Rust shell preview (rev $REV). Needs the LLM-Manager backend
# running (Python install, default :9000). Overrides: SHELL_PORT, SHELL_HOST,
# BACKEND_ORIGIN, STATIC_DIR.
DIR="\$(dirname "\$(readlink -f "\$0")")"
export SHELL_PORT="\${SHELL_PORT:-3000}"
export SHELL_HOST="\${SHELL_HOST:-127.0.0.1}"
export BACKEND_ORIGIN="\${BACKEND_ORIGIN:-http://127.0.0.1:9000}"
export STATIC_DIR="\${STATIC_DIR:-\$DIR/usr/share/llm-manager/static}"
echo "LLM-Manager Rust shell preview (rev $REV)"
echo "  static: \$STATIC_DIR"
echo "  backend: \$BACKEND_ORIGIN  (start the Python manager first)"
echo "  listening: http://\$SHELL_HOST:\$SHELL_PORT"
exec "\$DIR/usr/bin/manager" shell
EOF
chmod +x "$APPDIR/AppRun"

cat > "$APPDIR/llm-manager-rust-shell.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=LLM-Manager Rust shell (preview)
Exec=AppRun
Icon=llm-manager
Terminal=true
Categories=Utility;Development;
EOF
if [ -f assets/favicon.svg ]; then
  cp assets/favicon.svg "$APPDIR/llm-manager.svg"
fi

[ -x "$CACHE/appimagetool" ] || fail "appimagetool not cached at $CACHE (build_appimage.sh downloads it)"
PATH="$CACHE/bin:$PATH" APPIMAGE_EXTRACT_AND_RUN=1 \
  "$CACHE/appimagetool" "$APPDIR" "$OUT/LLM-Manager-rust-shell-x86_64.AppImage"

# ---- Windows zip -----------------------------------------------------------
if [ -x target/x86_64-pc-windows-gnu/release/manager.exe ]; then
  STAGE="$OUT/win-stage"
  rm -rf "$STAGE"
  mkdir -p "$STAGE/rust-shell/frontend"
  cp target/x86_64-pc-windows-gnu/release/manager.exe "$STAGE/rust-shell/"
  cp -r frontend/out "$STAGE/rust-shell/frontend/out"
  cat > "$STAGE/rust-shell/run-shell.cmd" <<EOF
@echo off
rem LLM-Manager Rust shell preview (rev $REV). Backend must run first (:9000).
cd /d "%~dp0"
set SHELL_PORT=3000
set BACKEND_ORIGIN=http://127.0.0.1:9000
manager.exe shell
EOF
  ( cd "$STAGE" && zip -qrX "../LLM-Manager-rust-shell-windows-x86_64.zip" rust-shell )
  rm -rf "$STAGE"
else
  echo "NOTE: no windows exe yet — build with 'cargo build --release --target x86_64-pc-windows-gnu'" >&2
fi

ls -la "$OUT"
