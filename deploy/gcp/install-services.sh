#!/usr/bin/env bash
# Render the systemd unit templates for THIS machine, install them, and start everything.
#   bash deploy/gcp/install-services.sh
#
# Run this AFTER setup.sh and AFTER you have created deploy/gcp/cloudflared/config.yml.
# Safe to re-run (it re-renders and restarts the units).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV="$HOME/provenance-venv"
RUN_USER="$(id -un)"
CLOUDFLARED="$(command -v cloudflared || true)"
UNIT_SRC="$REPO/deploy/gcp/systemd"
# Qualtrics datasets and the Gmail login live OUTSIDE the git checkout, so the server
# can write them without `git pull` ever clashing with them.
QDATA="$HOME/provenance-data/qualtrics"
GMAIL_TOKEN="$HOME/provenance-data/gmail_token.json"

# --- sanity checks -----------------------------------------------------------
[ -x "$VENV/bin/uvicorn" ] || { echo "ERROR: venv missing at $VENV — run deploy/gcp/setup.sh first."; exit 1; }
[ -n "$CLOUDFLARED" ]      || { echo "ERROR: cloudflared not found — run deploy/gcp/setup.sh first."; exit 1; }
if [ ! -f "$REPO/deploy/gcp/cloudflared/config.yml" ]; then
  echo "ERROR: deploy/gcp/cloudflared/config.yml not found."
  echo "  Copy cloudflared/config.example.yml -> cloudflared/config.yml and fill in your"
  echo "  tunnel UUID, credentials path, and hostnames (see README.md step 5)."
  exit 1
fi

# Make sure the logger's on-disk log/record directory exists.
mkdir -p "$REPO/llm_witness/logs"

# Qualtrics data folder. The first time, bring over the datasets that were signed on a
# laptop and pushed to the repo. -n never overwrites, so re-running this is safe.
mkdir -p "$QDATA"
cp -Rpn "$REPO/survey_witness/outputs/." "$QDATA/" 2>/dev/null || true
if [ ! -f "$GMAIL_TOKEN" ]; then
  echo "NOTE: no Gmail login at $GMAIL_TOKEN yet. Qualtrics collection won't work until"
  echo "      you copy one there (see README.md, Qualtrics collection)."
fi

UNITS="provenance-llm provenance-qualtrics-generate cloudflared"

for u in $UNITS; do
  echo "==> installing $u.service"
  sed -e "s|__USER__|$RUN_USER|g" \
      -e "s|__REPO__|$REPO|g" \
      -e "s|__VENV__|$VENV|g" \
      -e "s|__CLOUDFLARED__|$CLOUDFLARED|g" \
      -e "s|__QDATA__|$QDATA|g" \
      -e "s|__GMAIL_TOKEN__|$GMAIL_TOKEN|g" \
      "$UNIT_SRC/$u.service" | sudo tee "/etc/systemd/system/$u.service" >/dev/null
done

# The Qualtrics collection run and the timer that starts it every 5 minutes. Only the
# timer is enabled; it starts the run itself.
for f in provenance-qualtrics-collect.service provenance-qualtrics-collect.timer; do
  echo "==> installing $f"
  sed -e "s|__USER__|$RUN_USER|g" \
      -e "s|__REPO__|$REPO|g" \
      -e "s|__VENV__|$VENV|g" \
      -e "s|__QDATA__|$QDATA|g" \
      -e "s|__GMAIL_TOKEN__|$GMAIL_TOKEN|g" \
      "$UNIT_SRC/$f" | sudo tee "/etc/systemd/system/$f" >/dev/null
done

sudo systemctl daemon-reload
# shellcheck disable=SC2086
sudo systemctl enable --now $UNITS
sudo systemctl enable --now provenance-qualtrics-collect.timer

echo
sleep 2
echo "==> status:"
# shellcheck disable=SC2086
systemctl is-active $UNITS provenance-qualtrics-collect.timer || true
echo
echo "All units installed. Your public URLs are the hostnames in cloudflared/config.yml."
echo "Check a service:   systemctl status provenance-llm"
echo "Follow its logs:   journalctl -u provenance-llm -f"
