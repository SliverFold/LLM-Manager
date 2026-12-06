#!/usr/bin/env bash
# Uninstall Strata: stop + remove all strata-* containers, remove the Docker
# image. The terminal CLI is left in place (it is small and harmless); remove
# it manually if wanted (see the output note).
set -euo pipefail

echo "=== Strata uninstall $(date) ==="

# 1) Stop + remove containers (2-minute grace so the model unloads cleanly)
for c in $(docker ps -a --filter "name=strata-" --format '{{.Names}}' 2>/dev/null || true); do
    echo "stopping container $c"
    docker stop --time 120 "$c" 2>/dev/null || true
    docker rm "$c" 2>/dev/null || true
done

# 2) Remove the Docker image — whatever tag family this machine pulled (the CUDA
#    build on NVIDIA, a rocm-gfx* build on AMD). A pinned tag here left the real
#    image behind on every machine.
for t in $(docker images "ghcr.io/niko1221/strata" --format '{{.Tag}}' 2>/dev/null); do
    echo "removing image ghcr.io/niko1221/strata:$t"
    docker rmi "ghcr.io/niko1221/strata:$t" 2>/dev/null || true
done

# 3) Note about the CLI (left in place)
if command -v strata >/dev/null 2>&1; then
    echo "terminal CLI still at $(command -v strata) — remove manually if unwanted"
fi

echo "=== Strata uninstall done ==="
