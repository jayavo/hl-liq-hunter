#!/usr/bin/env bash
# One-command VPS install of pk-arb (Ubuntu/Debian, run as root). Leaves liqhunter alone.
#   curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/main/pk-arb/deploy/bootstrap.sh | bash
# Before the PR is merged, install from the branch:  ... | BRANCH=<branch> bash
set -euo pipefail
REPO_URL="${REPO_URL:-https://github.com/jayavo/hl-liq-hunter.git}"
BRANCH="${BRANCH:-main}"
export DEBIAN_FRONTEND=noninteractive
command -v git >/dev/null || { apt-get update -y >/dev/null && apt-get install -y git >/dev/null; }
rm -rf /tmp/pkarb-src && git clone --depth 1 --branch "$BRANCH" "$REPO_URL" /tmp/pkarb-src
cd /tmp/pkarb-src/pk-arb && bash deploy/install.sh
