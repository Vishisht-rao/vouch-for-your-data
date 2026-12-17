#!/usr/bin/env bash
# Foreground smoke test — run both witnesses on 127.0.0.1 (plus the tunnel if config.yml exists).
# Ctrl-C stops everything. Real deployments use systemd (install-services.sh), not this.
#
# Uses the venv at ~/provenance-venv if present, otherwise falls back to whatever is on PATH
# (handy for a quick dev-machine dry run). Override the venv with:  VENV=/path bash run_all.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV="${VENV:-$HOME/provenance-venv}"
if [ -x "$VENV/bin/uvicorn" ]; then B="$VENV/bin/"; else B=""; fi   # "" => use PATH

pids=()
cleanup() { echo; echo "stopping..."; kill "${pids[@]}" 2>/dev/null || true; wait 2>/dev/null || true; }
trap cleanup EXIT INT TERM

( cd "$REPO/llm_witness" \
  && PROVENANCE_LOGS="$REPO/llm_witness/logs" BATCH_CONCURRENCY=5 \
     "${B}uvicorn" main:app --host 127.0.0.1 --port 8000 ) &
pids+=($!); echo "==> LLM logger          http://127.0.0.1:8000"

( cd "$REPO/survey_witness" \
  && PROVENANCE_HOSTED=1 "${B}gunicorn" generate_ui:server --bind 127.0.0.1:8056 ) &
pids+=($!); echo "==> Qualtrics generate  http://127.0.0.1:8056"

CFG="$REPO/deploy/gcp/cloudflared/config.yml"
if command -v cloudflared >/dev/null 2>&1 && [ -f "$CFG" ]; then
  cloudflared tunnel --no-autoupdate --config "$CFG" run provenance &
  pids+=($!); echo "==> cloudflared tunnel  (using $CFG)"
else
  echo "(no tunnel: cloudflared or config.yml missing — apps are local-only on 127.0.0.1)"
fi

echo; echo "All started. Press Ctrl-C to stop."
wait
