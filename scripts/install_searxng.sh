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
  echo "Writing $DIR/settings.yml (limiter off, JSON output, probe-chosen engines)"
  cat > "$DIR/settings.yml" <<YAML
use_default_settings: true
general:
  # SearXNG refuses to load wikipedia and wikidata (both default-enabled)
  # without a contact URL — it logs 'engine setup was not successful' for each
  # and the reference engines silently never answer. This instance binds to
  # localhost only, so a local contact is honest; point it at a real address if
  # the card is ever exposed beyond localhost.
  contact_url: mailto:admin@localhost
server:
  limiter: false
  image_proxy: true
  # 'container: localhost' tells the image it runs containerized — without it
  # every request logs a config warning that looks like a real failure.
  # secret_key is injected below (the image refuses to start on the default).
  container: localhost
  # Absolute URLs (image_proxy redirects, outgoing links) need a known origin;
  # with no base_url SearXNG builds them with an EMPTY host, and a caller that
  # hands the URL straight to an agent gets 'http:///go/v1/…' — unusable.
  base_url: http://127.0.0.1:${PORT}/
search:
  formats:
    - html
    - json
engines:
  # Probe-chosen 2026-12-21: these answer from a residential IP AND return
  # direct URLs. use_default_settings leaves the image's ~80 engines on, so the
  # bad ones have to be switched off here instead of hoped for.
  - name: bing
    disabled: false
  - name: yahoo
    disabled: false
  # No wikipedia on purpose: this build's wikipedia engine refuses to register
  # unless general.contact_url (SEARXNG_CONTACT_URL) is set, and logs three
  # ERROR lines at startup when you enable it anyway.
  # brave is disabled on purpose: without a Brave API key the image scrapes
  # search.brave.com and gets back relative /go/v1/<token> redirect paths —
  # 20 of 25 results had unusable URLs in the probe. Add a brave api_key here
  # if you have one and re-enable it. duckduckgo, google cse and qwant answer
  # 403 / "unusual traffic" from home IPs and only add latency.
  - name: brave
    disabled: true
  - name: duckduckgo
    disabled: true
  - name: google cse
    disabled: true
  - name: qwant
    disabled: true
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
  RAW=$(curl -s -m 6 "http://127.0.0.1:$PORT/search?q=hello&format=json")
  if printf '%s' "$RAW" | grep -q '"results"'; then
    echo "OK: SearXNG answering JSON on http://127.0.0.1:$PORT"
    # Liveness is not quality: a metasearch engine that answers with unusable
    # links is worse than no search at all, so report what the sample returned.
    TOT=$(printf '%s' "$RAW" | grep -o '"url":' | wc -l | tr -d ' ')
    BAD=$(printf '%s' "$RAW" | grep -o 'http:///' | wc -l | tr -d ' ')
    ENG=$(printf '%s' "$RAW" | grep -o '"engine": "[^"]*"' | sed 's/"engine": //' | sort -u | tr '\n' ' ')
    echo "  engines answering: ${ENG:-none}"
    echo "  result URLs: ${TOT:-0} total, ${BAD:-0} with an empty host"
    if [ "${BAD:-0}" -gt 0 ]; then
      echo "  WARN: some engine is handing back redirect links, not direct URLs."
      echo "        Open the SearXNG card's engine panel and disable it."
    fi
    echo "done"
    exit 0
  fi
done

echo "FAIL: container started but the JSON API did not answer within 120s."
docker logs --tail 20 "$CONTAINER" 2>&1 || true
exit 1
