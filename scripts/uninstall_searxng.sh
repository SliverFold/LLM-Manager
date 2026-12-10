#!/usr/bin/env bash
# Uninstall the Manager-managed SearXNG container: removes the container and
# its settings dir (~/.llm-manager/searxng). Nothing else is touched.
set -uo pipefail

CONTAINER="llm-manager-searxng"
DIR="$HOME/.llm-manager/searxng"

echo "== SearXNG uninstall =="
if command -v docker >/dev/null 2>&1; then
  if docker ps -a --filter "name=^/$CONTAINER$" --format '{{.Names}}' | grep -q .; then
    docker rm -f "$CONTAINER" && echo "Container removed."
  else
    echo "No container to remove."
  fi
else
  echo "Docker not available; skipping container removal."
fi
rm -rf "$DIR" && echo "Removed $DIR"
echo "done"
