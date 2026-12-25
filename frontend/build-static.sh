#!/usr/bin/env bash
# Static bundle for the Rust shell (crates/manager-server).
# The shell answers /api/autostart itself (APPIMAGE lives in the shell's env,
# and the /api/authorize gate probe + socket stamping are ported in Rust), so
# the Next route must not exist in the static bundle — it is moved aside for
# the build and restored right after. middleware.ts is inert under
# output:'export' (Next never runs it); the shell stamps headers itself.
set -e
cd "$(dirname "$0")"

MOVED=0
if [ -d app/api ]; then
  mv app/api .api-shell-handled
  MOVED=1
fi
restore() {
  if [ "$MOVED" = "1" ] && [ -d .api-shell-handled ]; then
    mkdir -p app
    mv .api-shell-handled app/api
  fi
}
trap restore EXIT

STATIC_EXPORT=1 npx next build "$@"
echo "==> static bundle in frontend/out (serve with STATIC_DIR=frontend/out)"
