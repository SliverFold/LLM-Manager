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

# ROCm series (major.minor) for the PyTorch wheel index, clamped to the
# indexes PyTorch actually publishes. /opt/rocm may be unversioned (e.g.
# ROCm 10.2 via distro packages), so read .info/version too.
torch_rocm_ver() {
  local v
  v="$(ls -d /opt/rocm-* 2>/dev/null | sed 's/.*rocm-//' | sort -Vr | head -1 | cut -d. -f1-2 || true)"
  [ -n "$v" ] || v="$(cut -d. -f1-2 /opt/rocm/.info/version 2>/dev/null || true)"
  case "${v%%.*}" in
    6) : ;;                       # 6.x keeps its own wheel index
    ''|*[!0-9]*) v="6.4" ;;       # unknown → safest published index
    *) v="7.0" ;;                 # ROCm 7+ uses torch's rocm7.0 wheels
  esac
  echo "$v"
}
