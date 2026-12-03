#!/usr/bin/env bash
# One-time setup: let normal users read the CPU package power counter
# (Intel RAPL interface — works on AMD too). Without this the manager
# shows GPU watts only; with it, the power row also shows CPU watts and
# the session Wh/cost include each service's estimated CPU slice.
#
# Usage:  sudo ./enable_cpu_power.sh
set -euo pipefail

RULE=/etc/udev/rules.d/60-powercap.rules
if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo:  sudo $0" >&2
  exit 1
fi

echo 'SUBSYSTEM=="powercap", KERNEL=="intel-rapl*", MODE="0444"' > "$RULE"
udevadm control --reload-rules
udevadm trigger --subsystem-match=powercap

F=/sys/class/powercap/intel-rapl:0/energy_uj
W=$(awk -v f="$F" 'BEGIN{print f}')
VAL=$(cat "$F" 2>/dev/null || echo READ-FAILED)
echo "Rule written to $RULE"
echo "Sanity: $F = $VAL"
[ "$VAL" = "READ-FAILED" ] && exit 1
echo "OK — the manager picks CPU watts up within a few seconds (no restart needed)."
