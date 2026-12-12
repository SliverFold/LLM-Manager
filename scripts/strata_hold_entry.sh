#!/bin/sh
# strata_hold_entry.sh — LLM-Manager entrypoint shim for Strata services.
#
# Strata's --vram-reserve-mib is ONE number for every card, but the engine
# sizes its expert cache from the VRAM that is actually FREE when it loads
# ("the VRAM reserve was lowered to %d MiB so the expert cache fits"). So to
# keep MORE free on one card than another, the card's per-card targets are
# split: the smallest becomes --vram-reserve-mib for every card, and the
# difference per card is claimed here by strata_reserve_hold BEFORE the engine
# starts probing. The engine then shrinks around it on its own.
#
# Only mounted/used when the service asks for per-card reserves (loaders/
# strata.py), on the AMD image. Requires: STRATA_RESERVE_HOLD="idx:MiB,..."
# with idx matching the engine's own CUDA0/CUDA1 numbering (same HIP order).
if [ -n "${STRATA_RESERVE_HOLD:-}" ]; then
  # The HIP runtime ships inside the engine component folder; its version is
  # pinned per image tag, so find it instead of hardcoding the path.
  ENGINE_DIR=$(ls -d /opt/strata/components/engine/*/ 2>/dev/null | tail -1)
  if [ -n "$ENGINE_DIR" ] && [ -e "${ENGINE_DIR}libamdhip64.so.7" ]; then
    LD_LIBRARY_PATH="$ENGINE_DIR${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
      /opt/llm-mgr/strata_reserve_hold "$STRATA_RESERVE_HOLD" &
    # Give the holder a moment to actually claim before the entrypoint starts
    # measuring free VRAM; hip init on a 2-card box is ~1 s.
    sleep 2
  else
    echo "llm-manager: no HIP runtime found; ignoring STRATA_RESERVE_HOLD=$STRATA_RESERVE_HOLD" >&2
  fi
fi
# Hand over exactly as the image's own ENTRYPOINT would (tini + entrypoint.sh,
# with the CMD args — usually "run" — passed through).
exec /usr/bin/tini -- /opt/strata/entrypoint.sh "$@"
