#!/usr/bin/env bash
# Install (or update) the Manager-managed SearXNG container: a self-hosted
# metasearch engine with a JSON API that agent tools (Local Research Agents,
# search MCP servers) use instead of scraping DuckDuckGo. Idempotent: pulls
# the latest image and recreates the container, keeping the settings volume.
set -uo pipefail

CONTAINER="llm-manager-searxng"
DIR="$HOME/.llm-manager/searxng"
PORT=8899

echo "== SearXNG install =="
command -v docker >/dev/null 2>&1 || { echo "FAIL: Docker is not available. Install Docker first."; exit 1; }
docker info >/dev/null 2>&1 || { echo "FAIL: the Docker daemon is not reachable."; exit 1; }

mkdir -p "$DIR"

echo "Pulling searxng/searxng:latest..."
docker pull searxng/searxng:latest || { echo "FAIL: image pull failed"; exit 1; }

# The container's searxng user is uid 1002; if it ever wrote into the bind
# mount it owns the files and the host user loses write access (sed/chmod
# "Permission denied" on the next run). Normalize: container owns, host group
# (uid 1000) co-writes via a setgid 2775 dir. Best-effort.
docker run --rm --entrypoint sh -v "$DIR:/fix" searxng/searxng:latest \
  -c 'chown -R 1002:1000 /fix 2>/dev/null; chmod -R 2775 /fix' >/dev/null 2>&1 || true

if [ ! -f "$DIR/settings.yml" ]; then
  echo "Writing $DIR/settings.yml (limiter off, JSON output, bing/brave/yahoo)"
  cat > "$DIR/settings.yml" <<'YAML'
use_default_settings: true
server:
  limiter: false
  image_proxy: true
  # 'container: localhost' tells the image it runs containerized — without it
  # every request logs a config warning that looks like a real failure.
  # secret_key is injected below (the image refuses to start on the default).
  container: localhost
search:
  formats:
    - html
    - json
engines:
  - name: bing
    disabled: false
  - name: brave
    disabled: false
  - name: yahoo
    disabled: false
YAML
else
  echo "Keeping existing $DIR/settings.yml"
fi

# The image hard-fails with "server.secret_key is not changed" when the
# default is left in place — inject a generated one if the file lacks it
# (covers configs written by older versions of this script).
if ! grep -q 'secret_key' "$DIR/settings.yml"; then
  SECRET="$(openssl rand -hex 32 2>/dev/null || head -c32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  sed -i "/^server:/a\\  secret_key: \"$SECRET\"" "$DIR/settings.yml"
  echo "Injected a generated server.secret_key"
fi

if docker ps -a --filter "name=^/$CONTAINER$" --format '{{.Names}}' | grep -q .; then
  echo "Recreating existing container..."
  docker rm -f "$CONTAINER" >/dev/null
fi

# --restart unless-stopped: survives reboots AND the Manager/AppImage closing.
# The card's Start/Stop toggle is the intended way to stop it.
echo "Starting container on 127.0.0.1:$PORT..."
docker run -d --name "$CONTAINER" \
  --restart unless-stopped \
  -p "127.0.0.1:$PORT:8080" \
  -v "$DIR:/etc/searxng" \
  searxng/searxng:latest >/dev/null || { echo "FAIL: docker run failed"; exit 1; }

echo "Waiting for the search API..."
for i in $(seq 1 60); do
  sleep 2
  if curl -s -m 4 "http://127.0.0.1:$PORT/search?q=hello&format=json" | grep -q '"results"'; then
    echo "OK: SearXNG answering JSON on http://127.0.0.1:$PORT"
    echo "done"
    exit 0
  fi
done

echo "FAIL: container started but the JSON API did not answer within 120s."
docker logs --tail 20 "$CONTAINER" 2>&1 || true
exit 1
