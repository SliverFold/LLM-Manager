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
    if [[ -z "$MODEL_NAME" ]]; then
        echo "ERROR: --download requires a model name"
        exit 1
    fi

    echo "Downloading model: ${MODEL_NAME}"

    # Check if the file already exists (skip download if so)
    # The model name maps to a .rad file in the models dir.
    # For now, we check for common file names.
    echo "NOTE: Model download is not yet fully wired. Use the Hugging Face CLI manually:"
    echo "  huggingface-cli download <repo> <file> --local-dir ${MODELS_DIR}"
    echo "  (skips download if the file already exists)"
fi

echo "=== Radiance installed ==="
echo "Image: $(docker images "$IMAGE" --format '{{.Tag}}')"
echo "Models dir: ${MODELS_DIR}"
