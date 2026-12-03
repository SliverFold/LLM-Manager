#!/usr/bin/env bash
# One-time setup: let normal users read the CPU package power counter
# (RAPL via the powercap framework — works on AMD too). Since
# CVE-2020-8694 (PLATYPUS) the kernel pins energy_uj to 0400 root; the
# manager shows GPU watts only until this opens the counter, then the
# power row also shows CPU watts and session Wh/cost include each
# service's estimated CPU slice.
#
# Usage:  sudo ./enable_cpu_power.sh
set -euo pipefail

RULE=/etc/udev/rules.d/60-powercap.rules
LOG=/home/j/logs/cpu_power_setup.log
mkdir -p "$(dirname "$LOG")" 2>/dev/null || true
say() { echo "$@"; echo "$(date -Is) script-v3 $*" >> "$LOG" 2>/dev/null || true; }

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo:  sudo $0" >&2
  exit 1
fi
say "run started (uid=$(id -u))"

if ! ls /sys/class/powercap/intel-rapl*: >/dev/null 2>&1; then
  say "No RAPL powercap device on this machine (/sys/class/powercap/intel-rapl:0 missing) — CPU package watts are not available here."
  exit 2
fi

# Persistent rule. NOTE: MODE= does nothing here — powercap entries are
# virtual devices and energy_uj is a sysfs ATTRIBUTE file, not a device
# node; udev can only change its mode by running chmod itself (Arch forum
# bbs.archlinux.org t=307345). ACTION==add re-fires every boot/module load.
cat > "$RULE" <<'EOF'
SUBSYSTEM=="powercap", ACTION=="add", TEST=="energy_uj", RUN+="/bin/chmod 0444 /sys%p/energy_uj"
EOF
udevadm control --reload-rules
udevadm trigger --subsystem-match=powercap --action=add

# udev only fires on add events — apply the same chmod now for this boot.
for f in /sys/class/powercap/intel-rapl*/energy_uj; do
  [ -e "$f" ] && chmod 0444 "$f"
done

F=/sys/class/powercap/intel-rapl:0/energy_uj
MODE=$(stat -c '%a' "$F" 2>/dev/null || echo missing)
case "$MODE" in
  444|644|666)
    say "OK — $F is mode $MODE. The manager picks CPU watts up within a few seconds (no restart needed)."
    ;;
  *)
    say "FAIL — $F is still mode $MODE even after root chmod (kernel refuses setattr? rule is in place for next boot)."
    exit 1
    ;;
esac
