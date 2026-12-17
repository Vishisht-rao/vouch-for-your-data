#!/usr/bin/env bash
# One-time setup on a fresh GCP VM (Debian 12).
#   bash deploy/gcp/setup.sh
#
# Installs system packages, a Python venv with both witnesses' dependencies, and cloudflared.
# Safe to re-run.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VENV="$HOME/provenance-venv"

echo "==> Repo: $REPO"
echo "==> Venv: $VENV"

# 1. System packages (python venv + curl for the cloudflared repo key).
sudo apt-get update
sudo apt-get install -y python3-venv python3-pip curl

# 2. Python venv covering both witnesses:
#      llm_witness/requirements.txt     -> VOUCH for LLM Evaluations
#      survey_witness/requirements.txt  -> VOUCH for Survey Data (site and collection timer)
python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install -r "$REPO/llm_witness/requirements.txt" -r "$REPO/survey_witness/requirements.txt"

# 3. cloudflared via the official Cloudflare apt repo (auto-updates with the system).
if ! command -v cloudflared >/dev/null 2>&1; then
  sudo mkdir -p --mode=0755 /usr/share/keyrings
  curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg \
    | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
  echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
    | sudo tee /etc/apt/sources.list.d/cloudflared.list >/dev/null
  sudo apt-get update
  sudo apt-get install -y cloudflared
fi

echo
echo "Setup complete."
echo "  python : $("$VENV/bin/python" --version)"
echo "  cloudflared : $(cloudflared --version 2>/dev/null | head -1)"
echo
echo "Next steps (see deploy/gcp/README.md):"
echo "  5) authorize the tunnel and create deploy/gcp/cloudflared/config.yml"
echo "  6) bash $REPO/deploy/gcp/install-services.sh"
