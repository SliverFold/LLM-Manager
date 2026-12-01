#!/bin/bash
# Deploy the LLM Manager frontend: build -> copy static assets -> restart service.
# The asset copy is REQUIRED for Next.js standalone builds (the standalone dir
# does NOT include .next/static/ or public/ — without it the page 404s on JS/CSS).
set -e
cd "$(dirname "$0")/frontend"

echo "==> Building the Next.js frontend..."
npm run build

echo "==> Copying static assets into the standalone dir (required)..."
# rm first: `cp -r` into an existing dir nests inside it instead of replacing
rm -rf .next/standalone/.next/static .next/standalone/public
mkdir -p .next/standalone/.next
cp -r .next/static .next/standalone/.next/static
cp -r public .next/standalone/public

echo "==> Restarting the frontend service..."
systemctl --user restart vllm-manager-frontend
sleep 4

echo "==> Verifying..."
fail=0
for url in "http://127.0.0.1:3000" "http://127.0.0.1:3000/api/services" "http://127.0.0.1:3000/api/gpu"; do
    code=$(curl -s -o /dev/null -w "%{http_code}" "$url" || true)
    echo "    $url -> HTTP $code"
    [ "$code" = "200" ] || fail=1
done
# White-screen detector: the page's own JS/CSS must actually load
page=$(curl -s "http://127.0.0.1:3000/" || true)
for chunk in $(printf '%s' "$page" | grep -oE '/_next/static/[^"]+\.(js|css)' | sort -u | head -25 || true); do
    c=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:3000${chunk}" || true)
    if [ "$c" != "200" ]; then
        echo "    missing asset: ${c:-000} ${chunk}"
        fail=1
    fi
done
if [ "$fail" -ne 0 ]; then
    echo "==> FAILED — page or assets not loading (see README 'white screen')"
    exit 1
fi
echo "==> Done. Hard-refresh the browser (Ctrl+Shift+R) to bust the cache."
