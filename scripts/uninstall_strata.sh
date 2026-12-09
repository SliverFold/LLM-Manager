#!/usr/bin/env bash
# Uninstall Strata: stop + remove all strata-* containers, remove the Docker
# image. The terminal CLI is left in place (it is small and harmless); remove
# it manually if wanted (see the output note).
set -euo pipefail

echo "=== Strata uninstall $(date) ==="

# 1) Stop + remove containers (2-minute grace so the model unloads cleanly).
#    Filter is the BARE 'strata' on purpose: service containers are
#    strata_<slug> (underscore, loaders/base.py make_service_key) while
#    helper containers were strata-*. 'strata-' matched neither and left
#    every service container running — which then pinned the image so step
#    2 failed and detect_strata kept reporting Installed.
for c in $(docker ps -a --filter "name=strata" --format '{{.Names}}' 2>/dev/null || true); do
    echo "stopping container $c"
    docker stop --time 120 "$c" 2>/dev/null || true
    docker rm "$c" 2>/dev/null || true
done

# 1b) Per-service data volumes (strata-data-<key>, loaders/strata.py).
#     Nothing else removed these; they silently accumulated per deleted service.
for v in $(docker volume ls --filter "name=strata-data" --format '{{.Name}}' 2>/dev/null || true); do
    echo "removing volume $v"
    docker volume rm "$v" 2>/dev/null || true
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

# Model packs are model data and deliberately NOT deleted (same policy as
# radiance/paiton weights) — but say so, they are the big thing on disk.
if [ -d "$HOME/Documents/Strata" ]; then
    echo "model packs kept at ~/Documents/Strata — delete manually for a full wipe"
fi

echo "=== Strata uninstall done ==="
