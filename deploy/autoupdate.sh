#!/usr/bin/env bash
# Pulls the latest code from GitHub and redeploys when main has a new commit.
# Run every 10 minutes by liqhunter-update.timer. Keeps config.toml, .env and data/ untouched.
set -euo pipefail
REPO_URL="$(cat /opt/liqhunter/.repo_url 2>/dev/null || echo https://github.com/jayavo/hl-liq-hunter.git)"
STAMP=/opt/liqhunter/.deployed
new="$(git ls-remote "$REPO_URL" refs/heads/main | cut -f1)"
[ -n "$new" ] || { echo "could not read $REPO_URL"; exit 1; }
[ "$new" = "$(cat "$STAMP" 2>/dev/null || true)" ] && exit 0
echo "updating to $new"
rm -rf /tmp/liqhunter-update && git clone -q --depth 1 "$REPO_URL" /tmp/liqhunter-update
cd /tmp/liqhunter-update
# run the test suite before deploying; a failing build is never installed
python3 -m venv /tmp/liqhunter-update/.venv
/tmp/liqhunter-update/.venv/bin/pip install -q . pytest pytest-asyncio
if ! /tmp/liqhunter-update/.venv/bin/python -m pytest -q tests; then
    echo "tests failed, not deploying $new"; exit 1
fi
rm -rf /tmp/liqhunter-update/.venv
bash deploy/install.sh
systemctl restart liqhunter
echo "$new" > "$STAMP"
echo "deployed $new"
