#!/usr/bin/env bash
# Install Strata: pull the Docker image built for this computer's card family +
# install the terminal CLI (strata launch/monitor/connect).
# Idempotent: re-running updates the image and refreshes the CLI.
# Tag: $1 when given (the manager resolves it), otherwise detected below.
set -euo pipefail

IMAGE="ghcr.io/niko1221/strata"
VERSION="0.2.27"

family() {
    # GHCR publishes one image per card family, all at the same version:
    #   cuda13 / cuda12   NVIDIA (driver 580+ for cuda13, 575+ for cuda12)
    #   rocm-gfx120x      AMD RDNA4 (R9700, RX 9070)
    #   rocm-gfx110x      AMD RDNA3 (RX 7000)
    #   rocm-gfx1151      AMD Ryzen AI APUs
    #   sycl              Intel Arc
    # Pulling the wrong family starts the container and then fails Strata's own
    # engine check, so the family is decided before the pull.
    if command -v rocm-smi >/dev/null 2>&1 || [ -e /dev/kfd ]; then
        gfx="$( (rocminfo 2>/dev/null || /opt/rocm/bin/rocminfo 2>/dev/null || true) \
                | sed -n 's/.*gfx\([0-9a-f]\{3,4\}\).*/\1/p' | head -1)"
        case "$gfx" in
            120*) echo rocm-gfx120x ;;
            115*) echo rocm-gfx1151 ;;
            110*) echo rocm-gfx110x ;;
            *)    echo "" ;;
        esac
    elif command -v nvidia-smi >/dev/null 2>&1; then
        drv="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -1 | cut -d. -f1)"
        if [ "${drv:-0}" -ge 580 ] 2>/dev/null; then echo cuda13; else echo cuda12; fi
    else
        echo ""
    fi
}

TAG="${1:-}"
if [ -z "$TAG" ]; then
    FAM="$(family)"
    if [ -n "$FAM" ]; then
        TAG="$VERSION-$FAM"
    else
        # Nothing detectable: keep the image that is already here (it runs).
        TAG="$(docker images "$IMAGE" --format '{{.Tag}}' 2>/dev/null | head -1 || true)"
    fi
fi
if [ -z "$TAG" ]; then
    echo "Could not tell which Strata image this computer needs." >&2
    echo "Pass it by hand: install_strata.sh <version>-<family>" >&2
    echo "  families: cuda13 cuda12 rocm-gfx120x rocm-gfx110x rocm-gfx1151 sycl" >&2
    exit 2
fi

echo "=== Strata install $(date) ==="

# 1) Docker image (the engine is prebuilt inside; models download on first start)
echo "--- pulling $IMAGE:$TAG ---"
docker pull "$IMAGE:$TAG"

# 2) Terminal CLI (no admin rights; installs into the home folder)
echo "--- installing terminal CLI ---"
if command -v strata >/dev/null 2>&1; then
    echo "strata CLI already present: $(command -v strata)"
    # Refresh it anyway (the installer is idempotent and upgrades in place).
    curl -fsSL --connect-timeout 15 --max-time 120 \
        https://github.com/Niko1221/Strata/releases/latest/download/install.sh \
        -o /tmp/strata-install.sh && sh /tmp/strata-install.sh || \
        echo "CLI refresh failed (existing CLI kept)"
else
    curl -fsSL --connect-timeout 15 --max-time 120 \
        https://github.com/Niko1221/Strata/releases/latest/download/install.sh \
        -o /tmp/strata-install.sh && sh /tmp/strata-install.sh
fi

# 3) Verify
echo "--- verifying ---"
docker images "$IMAGE" --format 'image: {{.Tag}}'
STRATA_BIN="$(command -v strata || echo ~/.local/bin/strata)"
"$STRATA_BIN" --version || echo "strata CLI not on PATH yet (open a new shell)"

echo "=== Strata install done ==="
