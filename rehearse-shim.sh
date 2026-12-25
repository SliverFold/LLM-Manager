#!/usr/bin/env bash
# rehearse-shim.sh — run the Rust manager-shim in REHEARSAL beside the live
# python shim, on SHADOW ports, and compare their /stats payloads.
#
# It never touches the live shim: it only READS the live shim's config and
# /stats (GET), binds shifted ports, and manages its own pidfile under
# .rehearse/. If any shadow port is already in use or collides with a live
# port, it refuses to start.
#
# usage:
#   ./rehearse-shim.sh start      # shadow shim: public=live+OFFSET, admin=LIVE_ADMIN+100
#   ./rehearse-shim.sh stop
#   ./rehearse-shim.sh status
#   ./rehearse-shim.sh compare    # structural diff of live vs rehearsal /stats
#   ./rehearse-shim.sh probe [live|rehearse]   # GET /v1/models (default: rehearse only)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIVE_CONFIG="${LIVE_CONFIG:-$HOME/.local/share/llm-manager/config/shim_config.json}"
LIVE_ADMIN="${LIVE_ADMIN:-9010}"
OFFSET="${OFFSET:-1000}"            # public_port shift
ADMIN_SHIFT="${ADMIN_SHIFT:-100}"   # admin port shift
BIN="${BIN:-$HERE/target/release/manager-shim}"
STATE="$HERE/.rehearse"
PIDF="$STATE/shim.pid"
CFG="$STATE/shim_config.json"
LOGF="$STATE/shim.log"
REH_ADMIN=$((LIVE_ADMIN + ADMIN_SHIFT))

port_in_use() { ss -tln 2>/dev/null | awk '{print $4}' | grep -Eq ":$1$"; }

running_pid() {
  [ -f "$PIDF" ] || return 1
  local p; p="$(cat "$PIDF" 2>/dev/null)" || return 1
  # only ever manage OUR process: confirm the cmdline is the rehearsal binary
  [ -n "$p" ] && grep -qa 'manager-shim' "/proc/$p/cmdline" 2>/dev/null && { echo "$p"; return 0; }
  return 1
}

case "${1:-status}" in
  start)
    mkdir -p "$STATE"
    if running_pid >/dev/null; then
      echo "already running (pid $(running_pid)) — ./rehearse-shim.sh stop first"; exit 1
    fi
    [ -f "$LIVE_CONFIG" ] || { echo "live config not found: $LIVE_CONFIG"; exit 1; }
    [ -x "$BIN" ] || { echo "building $BIN ..."; (cd "$HERE" && cargo build --release -p manager-shim) >/dev/null; }

    # shadow config: same services, public_port + OFFSET
    python3 - "$LIVE_CONFIG" "$CFG" "$OFFSET" <<'PY'
import json, sys
src, dst, off = sys.argv[1], sys.argv[2], int(sys.argv[3])
svcs = json.load(open(src))
for s in svcs:
    s["public_port"] = int(s["public_port"]) + off
json.dump(svcs, open(dst, "w"), indent=2)
PY

    # collision guard: shadow ports must be free and not live ports
    mapfile -t shadow_ports < <(python3 -c 'import json,sys; [print(s["public_port"]) for s in json.load(open(sys.argv[1]))]' "$CFG")
    shadow_ports+=("$REH_ADMIN")
    live_ports=("$LIVE_ADMIN")
    while read -r p; do live_ports+=("$p"); done < <(python3 -c 'import json,sys; [print(s["public_port"]) for s in json.load(open(sys.argv[1]))]' "$LIVE_CONFIG")
    for p in "${shadow_ports[@]}"; do
      for lp in "${live_ports[@]}"; do
        [ "$p" = "$lp" ] && { echo "REFUSE: shadow port $p equals a live port"; exit 1; }
      done
      port_in_use "$p" && { echo "REFUSE: shadow port $p already in use"; exit 1; }
    done

    setsid "$BIN" --config "$CFG" --admin "$REH_ADMIN" --pidfile "$PIDF" >"$LOGF" 2>&1 &
    sleep 1
    if running_pid >/dev/null; then
      echo "rehearsal shim up: pid $(running_pid)"
      python3 - "$CFG" <<'PY'
import json, sys
for s in json.load(open(sys.argv[1])):
    print(f'  public {s["public_port"]} -> {s["upstream_host"]}:{s["upstream_port"]} (key {s["key"]})')
PY
      echo "  admin  http://127.0.0.1:$REH_ADMIN/stats   (live: http://127.0.0.1:$LIVE_ADMIN/stats)"
    else
      echo "failed to start; log:"; tail -20 "$LOGF"; exit 1
    fi
    ;;

  stop)
    if p="$(running_pid)"; then
      kill -TERM "$p"
      for _ in $(seq 20); do running_pid >/dev/null || break; sleep 0.25; done
      running_pid >/dev/null && { echo "still up after SIGTERM (pid $p)"; exit 1; }
      echo "stopped"
    else
      echo "not running"; rm -f "$PIDF"
    fi
    ;;

  status)
    if p="$(running_pid)"; then echo "running (pid $p), log: $LOGF"; else echo "not running"; fi
    ;;

  probe)
    target="${2:-rehearse}"
    case "$target" in
      live)     url="http://127.0.0.1:$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[0]["public_port"])' "$LIVE_CONFIG")/v1/models" ;;
      rehearse) url="http://127.0.0.1:$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[0]["public_port"])' "$CFG")/v1/models" ;;
      *) echo "probe live|rehearse"; exit 1 ;;
    esac
    echo "GET $url"
    curl -sS -m 10 -w '\nHTTP %{http_code}\n' "$url" || true
    ;;

  compare)
    running_pid >/dev/null || { echo "rehearsal not running — ./rehearse-shim.sh start first"; exit 1; }
    REH_URL="http://127.0.0.1:$REH_ADMIN/stats" LIVE_URL="http://127.0.0.1:$LIVE_ADMIN/stats" python3 - <<'PY'
import json, os, urllib.request
live = json.load(urllib.request.urlopen(os.environ["LIVE_URL"], timeout=5))
reh  = json.load(urllib.request.urlopen(os.environ["REH_URL"],  timeout=5))

def flat(o, p=""):
    if isinstance(o, dict):
        for k, v in o.items():
            yield from flat(v, f"{p}.{k}" if p else k)
    elif isinstance(o, list):
        yield p, f"list[{len(o)}]"
    else:
        yield p, ("null" if o is None else type(o).__name__)

fa, fb = dict(flat(live)), dict(flat(reh))
EXPECTED_DIFF = {"shim.public_port", "shim.upstream"}  # shadow ports differ by design
problems = 0
rows = []
for k in sorted(set(fa) | set(fb)):
    ta, tb = fa.get(k), fb.get(k)
    if ta is None:      verdict = "MISSING-IN-LIVE"
    elif tb is None:    verdict = "MISSING-IN-REHEARSE"
    elif ta != tb:      verdict = "TYPE-DIFF"
    elif k in EXPECTED_DIFF: verdict = "expected-diff"
    else:               verdict = "ok"
    if verdict in ("MISSING-IN-LIVE", "MISSING-IN-REHEARSE", "TYPE-DIFF"):
        problems += 1
    rows.append((k, str(fa.get(k, "—")), str(fb.get(k, "—")), verdict))
for k, a, b, v in rows:
    print(f"{v:17s} {k:42s} live={a:12s} reh={b}")
print()
print("VALUE SPOT-CHECK (differences expected: uptime/traffic)")
svc = next(iter(live), None)
for k in ("total_requests", "requests_running", "loader", "sources"):
    lv = live.get(svc, {}).get(k) if svc else None
    rv = reh.get(svc, {}).get(k) if svc else None
    if k == "sources":
        lv, rv = sorted(lv or {}), sorted(rv or {})
    print(f"  {k}: live={lv} reh={rv}")
print()
print("STRUCTURAL VERDICT:", "PASS — payloads key/type compatible" if problems == 0 else f"{problems} PROBLEM(S)")
PY
    ;;

  *)
    sed -n '2,15p' "$0"; exit 1 ;;
esac
