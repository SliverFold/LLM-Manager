#!/usr/bin/env bash
# vllm-model-manager: shared GPU-vendor detection for the media backend
# installer scripts. Source this, then call detect_gpu_vendor.
#
# Echoes exactly one of: nvidia | amd | intel | cpu

detect_gpu_vendor() {
  if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi -L >/dev/null 2>&1; then
    echo nvidia; return
  fi
  local vga
  vga="$(lspci 2>/dev/null | grep -iE 'vga compatible|display controller|3d controller')"
  if echo "$vga" | grep -qiE 'advanced micro devices|amd/ati|\bati\b'; then
    echo amd; return
  fi
  if echo "$vga" | grep -qi 'intel'; then
    echo intel; return
  fi
  echo cpu
}

# Latest release tag for owner/repo WITHOUT api.github.com — the API is
# aggressively rate-limited from residential IPs and returns empty/429 bodies
# that crashed every json.load() consumer. The HTML /releases/latest redirect
# needs no auth and has no such limit; it 302s to /releases/tag/<TAG>.
latest_gh_tag() {
  curl -sI --max-time 25 "https://github.com/$1/releases/latest" 2>/dev/null \
    | tr -d '\r' | awk 'tolower($1)=="location:"{last=$2} END{print last}' \
    | sed -E 's#.*/tag/##' || true
}

# ROCm series (major.minor) for torch wheel selection. /opt/rocm may be
# unversioned (e.g. ROCm 10.2 via distro packages), so read .info/version too.
torch_rocm_ver() {
  local v
  v="$(ls -d /opt/rocm-* 2>/dev/null | sed 's/.*rocm-//' | sort -Vr | head -1 | cut -d. -f1-2 || true)"
  [ -n "$v" ] || v="$(cut -d. -f1-2 /opt/rocm/.info/version 2>/dev/null || true)"
  [ -n "$v" ] || v="6.4"
  echo "$v"
}

# Wheel index hosting torch for the installed ROCm. ROCm 8+ (e.g. 10.2):
# AMD's own index — download.pytorch.org only publishes up to rocm7.14 and
# those builds lack kernels for newer GPUs (gfx1201+). Older ROCm keeps the
# public PyTorch index.
torch_rocm_index() {
  local v="${1:-$(torch_rocm_ver)}"
  case "${v%%.*}" in
    ''|*[!0-9]*) echo "https://download.pytorch.org/whl/rocm6.4"; return ;;
  esac
  if [ "${v%%.*}" -ge 8 ]; then
    echo "https://stable.repo.amd.com/rocm/whl-next"
  else
    echo "https://download.pytorch.org/whl/rocm${v}"
  fi
}

# Install the torch trio into a venv ($1 = <venv>/bin/python) built for the
# machine's ROCm. uv is used when available: the AMD index answers bare
# listing requests with 403, and uv's ignore-error-codes (same pattern as
# install_vllm.sh) tolerates that. On AMD index, adds the per-GPU device-
# kernels extra (torch[device-gfxNNNN]) so the wheels actually run here.
rocm_torch_install() {
  local PY="${1:?usage: rocm_torch_install <venv python>}"
  local VENV INDEX UV GFX PKGS CFG rc
  VENV="$(dirname "$(dirname "$PY")")"
  INDEX="$(torch_rocm_index)"
  PKGS=(torch torchvision torchaudio)
  if [ "$INDEX" = "https://stable.repo.amd.com/rocm/whl-next" ]; then
    GFX="$(rocm-smi --showproductname --json 2>/dev/null | grep -oE '"GFX Version": *"[^"]+"' | head -1 | grep -oE 'gfx[0-9]+')"
    if [ -n "$GFX" ]; then
      PKGS=("torch[device-$GFX]" "torchvision[device-$GFX]" torchaudio)
    fi
  fi
  UV="$(command -v uv || true)"
  if [ -n "$UV" ]; then
    if [ "$INDEX" = "https://stable.repo.amd.com/rocm/whl-next" ]; then
      CFG="$(mktemp -d)"
      cat > "$CFG/uv.toml" <<'TOML'
[[index]]
name = "amd-torch"
url = "https://stable.repo.amd.com/rocm/whl-next/"
ignore-error-codes = [403, 404]

[[index]]
name = "pypi"
url = "https://pypi.org/simple/"
default = true
TOML
      (cd "$CFG" && "$UV" pip install -p "$VENV" "${PKGS[@]}")
      rc=$?
      rm -rf "$CFG"
    else
      "$UV" pip install -p "$VENV" "${PKGS[@]}" --index-url "$INDEX"
      rc=$?
    fi
    return $rc
  fi
  "$PY" -m pip install "${PKGS[@]}" --index-url "$INDEX"
}
