#!/usr/bin/env bash
# Build an AppImage of LLM-Manager (x86_64).
#
#   ./scripts/build_appimage.sh        ->  dist/LLM-Manager-x86_64.AppImage
#
# What it does:
#   - payload/app      = `git archive HEAD` (tracked files only — machine-local
#                        config/services.json etc. are gitignored and NEVER shipped)
#                        plus the prebuilt frontend/.next/standalone tree.
#   - payload/runtime  = a relocatable CPython (python-build-standalone) with the
#                        pinned requirements.txt installed as manylinux wheels,
#                        plus an official node LTS binary. The bundle needs no
#                        system python/node, and hardware detection stays runtime.
#   - AppRun (scripts/appimage/AppRun) mirrors the payload to
#     ~/.local/share/llm-manager on first run and starts/stops the same
#     backend+frontend the systemd units run.
#
# Requirements on the BUILD machine: git, curl, tar (with zstd), zstd, squashfs
# tools (mksquashfs). If squashfs-tools isn't installed, the script extracts it
# from the distro package file into the cache instead of installing anything.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
DIST="$REPO/dist"
APPDIR="$DIST/AppDir"
CACHE="${APPIMAGE_CACHE:-$HOME/.cache/llm-manager-appimage}"
ARCH=x86_64
OUT="$DIST/LLM-Manager-$ARCH.AppImage"

PY_TAG="3.12"          # bundled CPython series (broadest wheel compatibility)
NODE_MAJOR="20"        # node LTS series

say() { printf '\n=== %s\n' "$*"; }

mkdir -p "$CACHE/bin"

# --- 1. build tools (cached) -------------------------------------------------
say "toolchain"
if [ ! -x "$CACHE/appimagetool" ]; then
  curl -fL -o "$CACHE/appimagetool" \
    "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-$ARCH.AppImage"
  chmod +x "$CACHE/appimagetool"
fi

if ! command -v mksquashfs >/dev/null 2>&1; then
  if [ ! -x "$CACHE/bin/mksquashfs" ]; then
    say "mksquashfs not installed — extracting it from the distro package (no system install)"
    spec="$(curl -fsL 'https://archlinux.org/packages/search/json/?name=squashfs-tools' \
      | python3 -c 'import json,sys
r = json.load(sys.stdin)["results"][0]
print(r["repo"] + "/" + r["filename"])')"
    [ -n "$spec" ] || { echo "could not resolve a squashfs-tools package (install it manually if not on Arch)" >&2; exit 1; }
    echo "package: $spec"
    curl -fL -o "$CACHE/$(basename "$spec")" "https://geo.mirror.pkgbuild.com/$(dirname "$spec")/os/x86_64/$(basename "$spec")"
    mkdir -p "$CACHE/sq"
    tar --zstd -xf "$CACHE/$(basename "$spec")" -C "$CACHE/sq" 2>/dev/null || bsdtar -xf "$CACHE/$(basename "$spec")" -C "$CACHE/sq"
    cp "$CACHE/sq"/usr/bin/mksquashfs "$CACHE/sq"/usr/bin/unsquashfs "$CACHE/bin/" 2>/dev/null \
      || cp "$CACHE/sq"/usr/bin/mksquashfs "$CACHE/bin/"
  fi
fi
export PATH="$CACHE/bin:$PATH"

# --- 2. runtimes (cached downloads) ------------------------------------------
say "bundled runtimes (python + node)"
# The version-discovery APIs occasionally answer empty/HTML (CI saw a JSON
# decode crash on 0.5.415), so: authenticate when a token is present, retry,
# and fall back to a pinned known-good release instead of dying.
gh_get() {
  local hdr=() t
  [ -n "${GITHUB_TOKEN:-}" ] && hdr=(-H "Authorization: Bearer $GITHUB_TOKEN")
  for t in 1 2 3; do
    if curl -fsL "${hdr[@]}" "$1"; then return 0; fi
    sleep $((t * 3))
  done
  return 1
}
PY_FALLBACK_URL="https://github.com/astral-sh/python-build-standalone/releases/download/20261208/cpython-3.12.16+20261208-x86_64-unknown-linux-gnu-install_only.tar.gz"
NODE_FALLBACK="node-v20.20.2-linux-x64.tar.xz"
py_base="cpython-${PY_TAG}"
if [ ! -x "$CACHE/py/bin/python3" ]; then
  py_url="$(gh_get 'https://api.github.com/repos/astral-sh/python-build-standalone/releases/latest' \
    | python3 -c 'import json,sys,re
tag = re.escape("'"$PY_TAG"'")
for a in json.load(sys.stdin)["assets"]:
    n = a["name"]
    if re.match(rf"^cpython-{tag}\.[0-9]+\+.*-x86_64-unknown-linux-gnu-install_only\.tar\.gz$", n):
        print(a["browser_download_url"]); break' 2>/dev/null || true)"
  if [ -z "$py_url" ]; then
    py_url="$PY_FALLBACK_URL"
    echo "python: release API unavailable — pinned fallback"
  fi
  [ -n "$py_url" ] || { echo "no python-build-standalone $PY_TAG release found" >&2; exit 1; }
  echo "python: $py_url"
  curl -fL "$py_url" | tar xz -C "$CACHE"          # extracts to python/
  mv "$CACHE/python" "$CACHE/py"
fi
if [ ! -x "$CACHE/node/bin/node" ]; then
  node_file="$(curl -fsL "https://nodejs.org/dist/latest-v${NODE_MAJOR}.x/" \
    | grep -o "node-v${NODE_MAJOR}\.[0-9.]*-linux-x64\.tar\.xz" | sort -u | tail -1 || true)"
  [ -n "$node_file" ] || node_file="$NODE_FALLBACK"
  echo "node: $node_file"
  curl -fL "https://nodejs.org/dist/latest-v${NODE_MAJOR}.x/$node_file" | tar xJ -C "$CACHE"
  mv "$CACHE"/node-v${NODE_MAJOR}*linux-x64 "$CACHE/node"
fi

# --- 3. assemble AppDir -------------------------------------------------------
say "assembling AppDir"
rm -rf "$APPDIR"
mkdir -p "$APPDIR/payload/app" "$APPDIR/payload/runtime"
git -C "$REPO" archive HEAD | tar -x -C "$APPDIR/payload/app"   # tracked files only
# scripts/appimage/ ships the AppImage parts at fixed paths (AppRun at the
# root, gui.py at the app root just below) — the archived copy inside
# payload/app/scripts is dead weight that survives payload syncs forever.
rm -rf "$APPDIR/payload/app/scripts/appimage"

if [ ! -f "$REPO/frontend/.next/standalone/server.js" ]; then
  echo "frontend not built — run:  cd frontend && ./build.sh   first" >&2
  exit 1
fi
if [ ! -d "$REPO/frontend/.next/standalone/.next/static" ]; then
  echo "standalone tree is missing .next/static — build with frontend/build.sh (it copies static/public)" >&2
  exit 1
fi
mkdir -p "$APPDIR/payload/app/frontend/.next"
cp -a "$REPO/frontend/.next/standalone" "$APPDIR/payload/app/frontend/.next/standalone"

# Rust shell parts (gated at runtime by MANAGER_SHELL=1, see AppRun): the
# unified binary rides in the runtime tree, the STATIC_EXPORT=1 out/ tree is
# the shell's static dir (git archive skips it — out/ is ignored on purpose).
if [ -d "$REPO/frontend/out" ]; then
  cp -a "$REPO/frontend/out" "$APPDIR/payload/app/frontend/out"
fi
MGR_BIN="$REPO/target/release/manager"
if [ ! -x "$MGR_BIN" ] && command -v cargo >/dev/null; then
  ( cd "$REPO" && cargo build --release -p manager ) || true
fi
if [ -x "$MGR_BIN" ]; then
  mkdir -p "$APPDIR/payload/runtime/manager"
  cp "$MGR_BIN" "$APPDIR/payload/runtime/manager/manager"
  say "bundled Rust shell ($(du -h "$MGR_BIN" | cut -f1))"
else
  echo "WARNING: no cargo and no target/release/manager — AppImage ships without the Rust shell (MANAGER_SHELL stays off)" >&2
fi
# Phase B window (MANAGER_WINDOW=1 at runtime). Optional: tauri needs
# webkit2gtk dev headers on the builder; no binary just means the gate
# never opens and the python GUI path stays.
WIN_BIN="$REPO/target/release/manager-window"
if [ ! -x "$WIN_BIN" ] && [ -x "$MGR_BIN" ] && command -v cargo >/dev/null; then
  ( cd "$REPO" && cargo build --release -p manager-window ) >/dev/null 2>&1 || true
fi
if [ -x "$WIN_BIN" ]; then
  mkdir -p "$APPDIR/payload/runtime/manager"
  cp "$WIN_BIN" "$APPDIR/payload/runtime/manager/manager-window"
  say "bundled Rust window ($(du -h "$WIN_BIN" | cut -f1))"
fi
# NOTE: the standalone server never re-reads next.config at startup — the /api
# rewrite is frozen into .next/routes-manifest.json. AppRun repoints that
# manifest at each launch (scripts/appimage/AppRun).

# deps as manylinux wheels (compile-free -> portable); --only-binary fails loudly
# if any pin ever stops shipping a wheel, instead of baking host-compiled code in.
rm -rf "$CACHE/wheels"
"$CACHE/py/bin/python3" -m pip install -q --only-binary=:all: \
  -r "$APPDIR/payload/app/requirements.txt" --target "$CACHE/wheels"
cp -a "$CACHE/wheels" "$APPDIR/payload/runtime/wheels"
mkdir -p "$APPDIR/payload/runtime/node/bin"
cp "$CACHE/node/bin/node" "$APPDIR/payload/runtime/node/bin/node"
cp -a "$CACHE/py" "$APPDIR/payload/runtime/py"

echo "$(git -C "$REPO" rev-parse --short HEAD)-$(date -u +%Y%m%d%H%M)" > "$APPDIR/payload/app/BUILD_STAMP"

cp "$REPO/scripts/appimage/AppRun" "$APPDIR/AppRun"; chmod +x "$APPDIR/AppRun"
cp "$REPO/scripts/appimage/gui.py" "$APPDIR/payload/app/gui.py"
cp "$REPO/scripts/appimage/llm-manager.desktop" "$APPDIR/llm-manager.desktop"
cp "$REPO/assets/favicon.svg" "$APPDIR/llm-manager.svg"
# appimagetool wants a raster next to Icon=llm-manager or it warns about a
# missing .DirIcon (file-manager icon); generate one from the same SVG.
if command -v rsvg-convert >/dev/null; then
  rsvg-convert -w 256 -h 256 "$REPO/assets/favicon.svg" -o "$APPDIR/llm-manager.png"
  cp "$APPDIR/llm-manager.png" "$APPDIR/.DirIcon"
fi

# --- 4. pack ------------------------------------------------------------------
say "packing AppImage"
mkdir -p "$DIST"
rm -f "$OUT"
# appimagetool downloads the type2 runtime from GitHub every run; that endpoint
# intermittently 504s and kills the pack step. Cache it next to the other
# toolchain downloads and pass it explicitly when present.
RUNTIME_FLAG=()
if [ -f "$CACHE/runtime-$ARCH" ] && head -c 4 "$CACHE/runtime-$ARCH" | grep -q ELF; then
  RUNTIME_FLAG=(--runtime-file "$CACHE/runtime-$ARCH")
else
  curl -fL -o "$CACHE/runtime-$ARCH" \
    "https://github.com/AppImage/type2-runtime/releases/download/continuous/runtime-$ARCH"
  RUNTIME_FLAG=(--runtime-file "$CACHE/runtime-$ARCH")
fi
APPIMAGE_EXTRACT_AND_RUN=1 ARCH="$ARCH" "$CACHE/appimagetool" "${RUNTIME_FLAG[@]}" "$APPDIR" "$OUT"
rm -rf "$APPDIR"

say "done"
ls -lh "$OUT"
echo "test it:   \"$OUT\" status && \"$OUT\" start"
