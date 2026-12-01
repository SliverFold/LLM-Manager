#!/usr/bin/env bash
# LLM Model Manager — clean-slate reset ("get out of jail free").
#
# When the manager (or how it connects to Hermes) is in a bad state and you
# want a fresh start, this removes ONLY the manager's own footprint:
#
#   - the two systemd user services (vllm-manager-backend / -frontend) + unit files
#   - the manager's connection into Hermes: the Hermes webapp (browser chat UI
#     on :9120) is disabled — the manager's own "safe uninstall" of that part.
#     The Hermes Agent, its profiles and config are NOT touched.
#   - the connect state the manager wrote: the LLM_MANAGER_KEY export block in
#     ~/.bashrc / ~/.zshrc, and the managed marker blocks in ~/.codex/config.toml,
#     ~/.qwen/settings.json, ~/.aider.conf.yml (the AI tools themselves stay)
#   - the repo itself (clone, config/, services.json, venv, frontend build)
#
# KEPT BY DEFAULT (this is a reset, not a system wipe):
#   - all model backends: running containers (Radiance / Paiton / vLLM) keep
#     running, as do images and model weights
#   - LM Studio, the AI tools (codex / qwen-code / aider CLIs + venvs),
#     ~/.hermes (agent, profiles, memories), service logs, GPU drivers
#
# Opt-in extras for a deeper wipe:
#   --remove-containers   stop + remove the manager's docker containers
#   --remove-images       also remove those docker images (containers must go first)
#   --remove-logs         remove the manager services' log files (~/logs)
#   --remove-tools        uninstall codex + qwen-code (npm) and the aider/qwen venvs
#
# Usage:
#   ./uninstall_manager.sh --dry-run     # show exactly what would happen
#   ./uninstall_manager.sh               # confirm interactively, then reset
#   ./uninstall_manager.sh --yes         # no prompt (scripted use)
#
set -uo pipefail
cd "$(dirname "$0")"
REPO_ROOT="$(pwd)"

DRY=false
YES=false
REMOVE_CONTAINERS=false
REMOVE_IMAGES=false
REMOVE_LOGS=false
REMOVE_TOOLS=false
for arg in "$@"; do
  case "$arg" in
    --dry-run)           DRY=true ;;
    --yes|-y)            YES=true ;;
    --remove-containers) REMOVE_CONTAINERS=true ;;
    --remove-images)     REMOVE_IMAGES=true ;;
    --remove-logs)       REMOVE_LOGS=true ;;
    --remove-tools)      REMOVE_TOOLS=true ;;
    -h|--help)           sed -n '2,38p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

# Safety: the last step deletes REPO_ROOT — refuse to run unless this really
# is the manager repo (a copy of the script elsewhere must not run).
if [ ! -f "$REPO_ROOT/app.py" ] || [ ! -f "$REPO_ROOT/config/services.json" ]; then
  echo "Refusing to run: $REPO_ROOT is not the LLM-Manager repo (no app.py + config/services.json)." >&2
  exit 1
fi

run() {
  if $DRY; then echo "  DRY-RUN: $*"; else "$@"; fi
}

echo "=== LLM-Manager clean-slate reset ==="
$DRY && echo "(dry run — nothing will be changed)"
echo

# ---- Gather the manager's footprint from services.json -----------------------
# python writes a temp file that the shell sources — never eval of generated text
# (an unquoted "VAR=a b c" line would run b as a command).
SERVICES_JSON="$REPO_ROOT/config/services.json"
CONTAINERS=""
LOG_FILES=""
FOOT="$(mktemp)"
trap 'rm -f "$FOOT"' EXIT
if command -v python3 >/dev/null 2>&1; then
  python3 - "$SERVICES_JSON" "$FOOT" <<'PY'
import json, sys
path, out = sys.argv[1], sys.argv[2]
try:
    d = json.load(open(path))
except Exception:
    d = {}
names, logs = set(), set()
for key, svc in (d or {}).items():
    loader = svc.get('loader')
    cn = svc.get('container_name')
    if cn:
        names.add(cn)
    if loader in ('vllm', 'radiance', 'paiton'):
        names.add('mgr_' + key)
        lf = svc.get('log_file')
        if lf:
            logs.add(lf)   # LM Studio's log belongs to the app, not the manager
with open(out, 'w') as f:
    f.write('CONTAINERS="%s"\n' % ' '.join(sorted(n for n in names if n)))
    f.write('LOG_FILES="%s"\n' % ' '.join(sorted(logs)))
PY
  # shellcheck disable=SC1091
  . "$FOOT"
fi

EXISTING=""
if command -v docker >/dev/null 2>&1; then
  for c in $CONTAINERS; do
    docker inspect "$c" >/dev/null 2>&1 && EXISTING="$EXISTING $c"
  done
fi

IMAGES=""
if $REMOVE_IMAGES && [ -n "$EXISTING" ]; then
  for c in $EXISTING; do
    img="$(docker inspect --format '{{.Config.Image}}' "$c" 2>/dev/null || true)"
    if [ -n "$img" ]; then case " $IMAGES " in *" $img "*) ;; *) IMAGES="$IMAGES $img" ;; esac; fi
  done
fi

HERMES=""
export PATH="$HOME/.local/bin:$HOME/.hermes/bin:$HOME/.hermes/hermes-agent/.hermes/bin:$PATH"
command -v hermes >/dev/null 2>&1 && HERMES="$(command -v hermes)"

# ---- Show the plan -------------------------------------------------------------
echo "Will remove:"
echo "  systemd user services : vllm-manager-backend, vllm-manager-frontend (+ unit files)"
if $REMOVE_CONTAINERS && [ -n "$EXISTING" ]; then
  echo "  docker containers     :$EXISTING"
  if $REMOVE_IMAGES; then
    [ -n "$IMAGES" ] && echo "  docker images        :$IMAGES" || echo "  docker images        : none"
  fi
elif [ -n "$EXISTING" ]; then
  echo "  docker containers     : KEPT, still running:$EXISTING"
  echo "                          (pass --remove-containers to stop + remove)"
else
  echo "  docker containers     : none found (kept either way)"
fi
if [ -n "$HERMES" ]; then
  echo "  hermes chat wiring    : disable the Hermes webapp (chat UI on :9120) — Hermes itself stays"
else
  echo "  hermes chat wiring    : hermes not found — nothing to do"
fi
echo "  connect state         : LLM_MANAGER_KEY block in ~/.bashrc, ~/.zshrc;"
echo "                          managed blocks in ~/.codex/config.toml, ~/.qwen/settings.json, ~/.aider.conf.yml"
$REMOVE_LOGS && echo "  service logs          : ${LOG_FILES:-none}"
$REMOVE_TOOLS && echo "  AI tools              : codex + qwen-code (npm), ~/aider-venv, ~/qwen-tools-venv, npm PATH rc block"
echo "  the repo itself       : $REPO_ROOT"
echo
echo "Kept by default: running model backends, images, weights, LM Studio, the AI tools, ~/.hermes, logs."
echo

if $DRY; then
  echo "Dry run complete — nothing was changed. Re-run without --dry-run to execute."
  exit 0
fi

if ! $YES; then
  printf 'This resets the manager and removes its repo (backends keep running). Proceed? [y/N] '
  read -r ans
  case "$ans" in
    y|Y|yes|YES) ;;
    *) echo "Aborted — nothing changed."; exit 1 ;;
  esac
fi

# ---- 1. systemd user services ---------------------------------------------------
echo "[1/6] Stop + disable manager services"
systemctl --user stop vllm-manager-frontend.service vllm-manager-backend.service 2>/dev/null || true
systemctl --user disable vllm-manager-frontend.service vllm-manager-backend.service 2>/dev/null || true
run rm -f "$HOME/.config/systemd/user/vllm-manager-backend.service" \
          "$HOME/.config/systemd/user/vllm-manager-frontend.service"
$DRY || systemctl --user daemon-reload

# ---- 2. model backends ------------------------------------------------------------
if $REMOVE_CONTAINERS && [ -n "$EXISTING" ]; then
  echo "[2/6] Stop + remove manager model containers"
  for c in $EXISTING; do
    if $DRY; then echo "  DRY-RUN: docker rm -f $c"
    elif docker rm -f "$c" >/dev/null 2>&1; then echo "  removed container: $c"
    else echo "  could not remove: $c (continuing)"; fi
  done
  for img in $IMAGES; do
    if $DRY; then echo "  DRY-RUN: docker rmi $img"
    elif docker rmi "$img" >/dev/null 2>&1; then echo "  removed image: $img"
    else echo "  could not remove image: $img (in use or missing — continuing)"; fi
  done
else
  echo "[2/6] Keeping model backends running (pass --remove-containers to stop + remove)"
fi

# ---- 3. Hermes chat wiring ----------------------------------------------------------
echo "[3/6] Reset manager -> Hermes chat wiring"
if [ -n "$HERMES" ]; then
  if $DRY; then
    echo "  DRY-RUN: hermes config set webapp.enabled false"
  else
    if "$HERMES" config set webapp.enabled false >/dev/null 2>&1; then
      echo "  Hermes webapp disabled (Hermes Agent + profiles untouched)"
    else
      echo "  warning: could not disable the Hermes webapp (continuing)"
    fi
  fi
else
  echo "  hermes not installed — nothing to do"
fi

# ---- 4. connect state (managed blocks only) -------------------------------------------
echo "[4/6] Remove managed marker blocks from rc files and tool configs"
strip_range() { # $1=file  $2=start-regex  $3=end-regex
  [ -f "$1" ] || return 0
  if grep -qE "$2" "$1"; then
    if $DRY; then
      echo "  DRY-RUN: strip managed block from $1"
    else
      tmp="$(mktemp)"
      awk -v s="$2" -v e="$3" '$0 ~ s {skip=1} !skip {print} $0 ~ e {skip=0}' "$1" > "$tmp" && mv "$tmp" "$1"
      echo "  stripped managed block from $1"
    fi
  fi
}
for rc in "$HOME/.bashrc" "$HOME/.zshrc"; do
  strip_range "$rc" '^# >>> LLM-Manager' '^# <<< LLM-Manager'
  if $REMOVE_TOOLS && grep -q '^# LLM Manager: npm user prefix' "$rc" 2>/dev/null; then
    if $DRY; then
      echo "  DRY-RUN: strip npm PATH block from $rc"
    else
      tmp="$(mktemp)"
      awk '$0 ~ /^# LLM Manager: npm user prefix/ {skip_next=1; next} skip_next {skip_next=0; next} {print}' "$rc" > "$tmp" && mv "$tmp" "$rc"
      echo "  stripped npm PATH block from $rc"
    fi
  fi
done
strip_range "$HOME/.codex/config.toml" '^# >>> LLM-Manager connect' '^# <<< LLM-Manager connect'
strip_range "$HOME/.aider.conf.yml"    '^# >>> LLM-Manager connect' '^# <<< LLM-Manager connect'
# qwen: JSON has no comment markers — drop managed provider entries by name
if [ -f "$HOME/.qwen/settings.json" ] && command -v python3 >/dev/null 2>&1; then
  if grep -q 'LLM-Manager connect' "$HOME/.qwen/settings.json"; then
    if $DRY; then
      echo "  DRY-RUN: remove managed provider entries from $HOME/.qwen/settings.json"
    else
      if python3 - "$HOME/.qwen/settings.json" <<'PY'
import json, os, sys
p = sys.argv[1]
d = json.load(open(p))
prov = (d.get('modelProviders') or {}).get('openai')
if isinstance(prov, list):
    kept = [e for e in prov if 'LLM-Manager connect' not in (e.get('name') or '')]
    if len(kept) != len(prov):
        d['modelProviders']['openai'] = kept
        tmp = p + '.tmp'
        json.dump(d, open(tmp, 'w'), indent=2)
        os.replace(tmp, p)
        print('  removed managed provider entries from ~/.qwen/settings.json')
PY
      then :; else echo "  warning: could not clean ~/.qwen/settings.json (continuing)"; fi
    fi
  fi
fi

# ---- 5. opt-in extras: logs + tools ------------------------------------------------------
if $REMOVE_LOGS; then
  echo "[5/6] Remove service log files"
  for lf in $LOG_FILES; do run rm -f "$lf"; done
else
  echo "[5/6] Keeping service logs (pass --remove-logs to delete)"
fi
if $REMOVE_TOOLS; then
  echo "      Uninstall AI tools"
  command -v npm >/dev/null 2>&1 && run npm uninstall -g @openai/codex @qwen-code/qwen-code
  run rm -rf "$HOME/aider-venv" "$HOME/qwen-tools-venv"
else
  echo "      Keeping AI tools (pass --remove-tools to uninstall codex/qwen-code/aider)"
fi

# ---- 6. the repo itself (LAST — the script lives in it) ----------------------------------
echo "[6/6] Remove the manager repo: $REPO_ROOT"
run rm -rf "$REPO_ROOT"
echo
echo "Done. The manager is reset — backends, tools and Hermes are as they were."
echo "Reinstall: git clone <this repo> LLM-Manager && cd LLM-Manager && ./setup.sh"
echo "(The manager UI re-enables the Hermes webapp when Hermes is (re)installed from it.)"
exit 0
