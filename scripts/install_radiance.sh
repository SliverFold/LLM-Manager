#!/usr/bin/env bash
# Radiance installer: pull the Docker image and set up the model directory.
# Usage: install_radiance.sh [--download <model-name>]
#   (no args) = pull the image + create the models directory
#   --download <model> = download a .rad model from Hugging Face
set -euo pipefail

MODELS_DIR="${HOME}/radiance/models"
IMAGE="stilldeadcode/radiance"

echo "=== Radiance Installer ==="

# Check Docker
if ! command -v docker &>/dev/null; then
    echo "ERROR: docker not found. Install Docker first."
    exit 1
fi

# Pull the image
echo "Pulling ${IMAGE}..."
docker pull "$IMAGE"

echo "Creating models directory: ${MODELS_DIR}"
mkdir -p "$MODELS_DIR"

# Download a model if requested
if [[ "${1:-}" == "--download" ]]; then
    MODEL_NAME="${2:-}"
    REPO="${3:-}"
    FILE="${4:-}"
    if [[ -z "$MODEL_NAME" || -z "$REPO" || -z "$FILE" ]]; then
        echo "ERROR: --download requires a model name, repo, and file"
        exit 1
    fi

    if [[ -f "${MODELS_DIR}/${FILE}" ]]; then
        echo "Model ${FILE} already present — skipping download."
    else
        echo "Downloading ${REPO}/${FILE} -> ${MODELS_DIR} ..."
        # The ~/.local/bin/hf CLI may have a broken shebang; call
        # huggingface_hub through any python that actually has it (HF token
        # in ~/.huggingface/token). Probe instead of hard-coding an
        # interpreter path.
        HFPY=""
        for cand in hf python3 python3.14 python3.13 python3.12; do
          CB="$(command -v "$cand" || true)"
          [ -n "$CB" ] || continue
          if [ "$cand" = hf ] || env -u VIRTUAL_ENV "$CB" -c 'import huggingface_hub.cli.hf' >/dev/null 2>&1; then
            HFPY="$CB"; break
          fi
        done
        [ -n "$HFPY" ] || { echo "ERROR: no python with huggingface_hub found — install it (pip install huggingface_hub) first."; exit 1; }
        case "$HFPY" in
          */hf) env -u VIRTUAL_ENV "$HFPY" download "$REPO" "$FILE" --local-dir "$MODELS_DIR" ;;
          *)    env -u VIRTUAL_ENV "$HFPY" -m huggingface_hub.cli.hf download "$REPO" "$FILE" --local-dir "$MODELS_DIR" ;;
        esac
    fi
fi

echo "=== Radiance installed ==="
echo "Image: $(docker images "$IMAGE" --format '{{.Tag}}')"
echo "Models dir: ${MODELS_DIR}"
