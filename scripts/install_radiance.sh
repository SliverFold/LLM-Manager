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

    # Look up the model in the catalog (the backend passes the display name,
    # but the script needs the repo/file — use the HF download directly)
    echo "Downloading model: ${MODEL_NAME}"

    # The model download uses hf download (or huggingface-cli)
    # The exact repo/file is determined by the backend's RADIANCE_MODELS catalog.
    # For now, we use the display name to construct the HF path.
    # This will be refined when the full catalog is wired in.
    echo "Model download: ${MODEL_NAME}"
    echo "NOTE: Model download is not yet fully wired. Use the Hugging Face CLI manually:"
    echo "  huggingface-cli download <repo> <file> --local-dir ${MODELS_DIR}"
fi

echo "=== Radiance installed ==="
echo "Image: $(docker images "$IMAGE" --format '{{.Tag}}')"
echo "Models dir: ${MODELS_DIR}"
