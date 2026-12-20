#!/usr/bin/env bash
# Install (or check for) Docker, the daemon the Manager's container-backed jobs
# talk to: Paiton (paiton-vllm-plugin image), SearXNG (:8899), radiance.
#
#   install_docker.sh            install, then enable + start the service
#   install_docker.sh --check    print what this machine has; change nothing
#   install_docker.sh --with-group   also add the Manager's user to the docker
#                                    group (OFF by default: that is a standing
#                                    root-equivalent grant, so it is asked for)
#
# Docker is a machine-level package: the install and `systemctl enable` need
# root. A job log cannot answer a password prompt, so this script uses
# passwordless sudo when sudoers allows it and otherwise prints the exact
# commands for a terminal and exits 2. That is deliberate (same convention as
# uninstall_lmstudio.sh's .deb branch) -- a half-rootless Docker install is
# worse than a clear instruction.
#
# The distro paths below are the package-manager defaults (docker / docker.io /
# docker-ce), not get.docker.com's apt/dnf repo: fewer moving parts, and the
# Manager only needs a working engine. The pacman path was run on the dev box
# (CachyOS); the apt-get/dnf/zypper paths are written from their documented
# package names and are not run here.
set -uo pipefail

CHECK=0
WITH_GROUP=0
for a in "$@"; do
  case "$a" in
    --check) CHECK=1 ;;
    --with-group) WITH_GROUP=1 ;;
    *) echo "unknown argument: $a (expected --check / --with-group)"; exit 2 ;;
  esac
done

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  if sudo -n true 2>/dev/null; then
    SUDO="sudo -n"
  fi
fi

report_state() {
  echo "== Docker state =="
  if command -v docker >/dev/null 2>&1; then
    echo "cli:    $(command -v docker)"
    docker --version 2>&1 | sed 's/^/ver:    /'
  else
    echo "cli:    not installed"
  fi
  if docker info >/dev/null 2>&1; then
    echo "daemon: reachable"
    docker info --format 'daemon: engine {{.ServerVersion}}' 2>/dev/null | head -1
  else
    echo "daemon: not reachable"
    [ -S /var/run/docker.sock ] && echo "socket: /var/run/docker.sock exists (a service or CLI problem, not a missing install)"
  fi
  command -v systemctl >/dev/null 2>&1 && \
    echo "service: $(systemctl is-enabled docker 2>/dev/null || echo unknown) / $(systemctl is-active docker 2>/dev/null || echo unknown)"
  id -nG "${SUDO_USER:-$(id -un)}" 2>/dev/null | grep -qw docker \
    && echo "group:  $(id -un) is in the docker group" \
    || echo "group:  $(id -un) is NOT in the docker group (the docker CLI will need sudo)"
}

report_state
[ "$CHECK" -eq 1 ] && { echo "(--check: nothing changed)"; exit 0; }

if docker info >/dev/null 2>&1; then
  echo "Docker is already installed and the daemon answers; nothing to do."
  exit 0
fi

PKGMGR=""
for pm in pacman apt-get dnf zypper; do
  command -v "$pm" >/dev/null 2>&1 && { PKGMGR="$pm"; break; }
done
if [ -z "$PKGMGR" ]; then
  echo "FAIL: no known package manager (pacman/apt-get/dnf/zypper)."
  echo "      Install Docker for this distribution yourself, then re-run:"
  echo "      https://docs.docker.com/engine/install/"
  exit 1
fi

case "$PKGMGR" in
  pacman)  PKGS="docker";     INST="pacman -S --noconfirm --needed docker" ;;
  apt-get) PKGS="docker.io";  INST="apt-get update && apt-get install -y docker.io" ;;
  dnf)     PKGS="docker-ce";  INST="dnf -y install dnf-plugins-core && dnf -y install dnf-utils && dnf config-manager --add-repo https://download.docker.com/linux/docker-ce.repo && dnf -y install docker-ce docker-ce-cli containerd.io" ;;
  zypper)  PKGS="docker";     INST="zypper --non-interactive in docker" ;;
esac

if [ -z "$SUDO" ]; then
  echo
  echo "This needs root, and a job log cannot answer a sudo password prompt."
  echo "Run these in a terminal, then re-open the card:"
  echo "  sudo $INST"
  command -v systemctl >/dev/null 2>&1 && echo "  sudo systemctl enable --now docker"
  echo "  # optional, so the Manager's account can use docker without sudo:"
  echo "  sudo usermod -aG docker ${SUDO_USER:-$(id -un)}   # then sign out and back in"
  exit 2
fi

echo
echo "== Installing with $PKGMGR =="
# shellcheck disable=SC2086  # $SUDO is intentionally word-split (empty or 'sudo -n')
$SUDO sh -c "$INST" || { echo "FAIL: $PKGMGR could not install $PKGS"; exit 1; }

if command -v systemctl >/dev/null 2>&1; then
  echo "Enabling the docker service..."
  $SUDO systemctl enable --now docker || echo "WARN: systemctl enable --now docker failed - start it by hand"
fi

if [ "$WITH_GROUP" -eq 1 ]; then
  TARGET="${SUDO_USER:-$(id -un)}"
  echo "Adding $TARGET to the docker group (root-equivalent; sign out and back in for it to apply)..."
  $SUDO usermod -aG docker "$TARGET" || echo "WARN: usermod -aG docker $TARGET failed"
else
  echo "Not touching group membership. To let ${SUDO_USER:-$(id -un)} use docker without sudo:"
  echo "  sudo usermod -aG docker ${SUDO_USER:-$(id -un)}    # then sign out and back in"
fi

echo
report_state
if docker info >/dev/null 2>&1; then
  echo "Docker is up."
  exit 0
fi
# A group grant only lands at the next login, so a failing probe right now does
# not mean the install failed.
echo "Installed. If the daemon line above still says not reachable, re-check with: sudo docker info"
exit 0
