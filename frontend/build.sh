#!/usr/bin/env bash
# Build the Next.js frontend and deploy it to the standalone server.
#
# Next.js `output: 'standalone'` produces .next/standalone/server.js but does
# NOT copy the static assets (.next/static) or public/ into the standalone
# tree. The systemd service (vllm-manager-frontend) runs from .next/standalone,
# so without this copy the CSS/JS 404 and the UI shows a white screen.
#
# This script does the full build + copy + restart in one step.
set -euo pipefail

cd "$(dirname "$0")"   # the frontend/ dir

# setup.sh installs deps once; an updater path (git pull -> build) can land on a
# checkout where node_modules was never installed, or where package.json changed
# under it. npx's implicit fallback does not save a git install here, so install
# from the lockfile instead of letting 'next build' fail on a missing toolchain.
if [ ! -d node_modules ] && [ -f package-lock.json ]; then
  echo "==> installing frontend dependencies (node_modules missing)"
  npm ci || npm install || { echo "FAILED: npm could not install frontend dependencies"; exit 1; }
fi

# STATIC_EXPORT=1: an export has nowhere to put a Next-native API route. Next
# fails the build outright ("export const dynamic = force-static ... not
# configured on route /api/autostart"), and force-static would be a lie — that
# route reads and writes files. Route handlers belong to the server, and in this
# build shape the server IS the Rust shell (crates/manager-server/src/autostart.rs
# answers GET+POST /api/autostart with the same JSON the Next route did). So take
# the API routes out of the app tree for the export and put them back afterwards,
# trap-covered so a failed build cannot leave them stashed.
if [ "${STATIC_EXPORT:-0}" = 1 ] && [ -d app/api ]; then
  mv app/api .app_api_stashed
  trap 'if [ -d .app_api_stashed ]; then mv .app_api_stashed app/api; fi' EXIT
  echo "==> export build: app/api set aside (the Rust shell answers those routes)"
fi

echo "==> next build"
npx next build

# STATIC_EXPORT=1 (Rust shell path): `output: "export"` wrote out/ — there is
# NO .next/standalone to decorate and no service to restart. out/ is the
# artifact; the shell serves it. Exiting here keeps a local export build from
# restarting the live Next unit with an export tree (which has no server.js).
if [ "${STATIC_EXPORT:-0}" = 1 ]; then
  if [ -f out/index.html ]; then echo "OK (out/ ready for the Rust shell)"; else echo "FAILED: out/index.html missing" >&2; exit 1; fi
  exit 0
fi

echo "==> copying static assets into the standalone tree"
# rm first: `cp -r` into an existing dir nests inside it instead of replacing
# (a nested/out-of-sync static dir = the white-screen bug, see README)
rm -rf .next/standalone/.next/static .next/standalone/public
mkdir -p .next/standalone/.next
cp -r .next/static .next/standalone/.next/static
if [ -d public ]; then
  cp -r public .next/standalone/public
fi

echo "==> installing gateway wrapper (X-Manager-Remote socket stamp)"
# manager-server.js stamps the real client socket before Next sees the
# request (see its header comment); the systemd unit keeps pointing at
# server.js, which is now the wrapper.
if [ -f manager-server.js ] && [ -f .next/standalone/server.js ]; then
  cp .next/standalone/server.js .next/standalone/server-real.js
  cp manager-server.js .next/standalone/server.js
fi

echo "==> restarting frontend service"
if systemctl --user cat vllm-manager-frontend.service >/dev/null 2>&1; then
  systemctl --user restart vllm-manager-frontend.service
  sleep 4

  code=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:3000/" || true)
  echo "==> frontend HTTP $code"
  if [ "$code" != "200" ]; then
    echo "FAILED (expected 200, got ${code:-000})"
    exit 1
  fi

  # White-screen detector: a page that answers 200 but 404s on its own JS/CSS
  # renders as a blank page with bare buttons + text. Fail loudly instead of
  # printing OK for it.
  page=$(curl -s "http://127.0.0.1:3000/" || true)
  bad=0
  for chunk in $(printf '%s' "$page" | grep -oE '/_next/static/[^"]+\.(js|css)' | sort -u | head -25 || true); do
    c=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:3000${chunk}" || true)
    if [ "$c" != "200" ]; then
      bad=$((bad + 1))
      echo "  missing asset: ${c:-000} ${chunk}"
    fi
  done
  if [ "$bad" -gt 0 ]; then
    echo "FAILED: ${bad} asset(s) not loading — this is the white-screen state (stale/misplaced static; see README 'white screen')"
    exit 1
  fi

  echo "==> frontend HTTP 200, all assets OK"
  echo "OK"
else
  echo "==> no frontend unit installed yet — nothing to restart (setup.sh starts it in step 4/4)"
  echo "OK"
fi
