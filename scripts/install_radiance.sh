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
        # The ~/.local/bin/hf CLI has a broken shebang; call huggingface_hub
        # through the system python (HF token in ~/.huggingface/token).
        env -u VIRTUAL_ENV /usr/bin/python3.14 -m huggingface_hub.cli.hf download \
            "$REPO" "$FILE" --local-dir "$MODELS_DIR"
    fi
fi

echo "=== Radiance installed ==="
echo "Image: $(docker images "$IMAGE" --format '{{.Tag}}')"
echo "Models dir: ${MODELS_DIR}"
