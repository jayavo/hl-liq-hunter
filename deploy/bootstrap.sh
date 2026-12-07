#!/usr/bin/env bash
# One-command VPS install (Ubuntu/Debian, run as root):
#   curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/main/deploy/bootstrap.sh | bash
# For a private repo, set REPO_URL to a URL that includes a read-only token first.
set -euo pipefail
REPO_URL="${REPO_URL:-https://github.com/jayavo/hl-liq-hunter.git}"
export DEBIAN_FRONTEND=noninteractive
apt-get update -y >/dev/null && apt-get install -y git >/dev/null
rm -rf /tmp/hl-liq-hunter && git clone --depth 1 "$REPO_URL" /tmp/hl-liq-hunter
cd /tmp/hl-liq-hunter && bash deploy/install.sh
