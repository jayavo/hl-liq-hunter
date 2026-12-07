#!/usr/bin/env bash
# Install/update fundbot as systemd service `fundbot` in /opt/fundbot. Keeps config.toml, .env and data/.
set -euo pipefail
APP=/opt/fundbot
export DEBIAN_FRONTEND=noninteractive
apt-get update -y >/dev/null && apt-get install -y python3 python3-venv python3-pip rsync >/dev/null
id fundbot >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin fundbot
mkdir -p "$APP"
rsync -a --exclude data --exclude data-demo --exclude config.toml --exclude .env ./ "$APP/"
[ -f "$APP/config.toml" ] || cp "$APP/config.example.toml" "$APP/config.toml"
[ -f "$APP/.env" ] || cp "$APP/.env.example" "$APP/.env"
chmod 600 "$APP/.env"
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q "$APP"
chown -R fundbot:fundbot "$APP"
cp "$APP/deploy/fundbot.service" /etc/systemd/system/fundbot.service
cat > /usr/local/bin/funddesk <<EOT
#!/usr/bin/env bash
# open the funding-bot dashboard (q closes it; the bot keeps running). funddesk --demo shows made-up data.
if [ "\${1:-}" = "--demo" ]; then cd /tmp && exec sudo -u fundbot $APP/.venv/bin/fundbot run --demo -c $APP/config.toml; fi
exec sudo -u fundbot $APP/.venv/bin/fundbot tui -c $APP/config.toml
EOT
cat > /usr/local/bin/fundprobe <<EOT
#!/usr/bin/env bash
# check Hyperliquid is reachable and print the coins paying the most funding right now
cd $APP && set -a && . $APP/.env && set +a && exec sudo -E -u fundbot $APP/.venv/bin/fundbot probe -c $APP/config.toml "\$@"
EOT
chmod +x /usr/local/bin/funddesk /usr/local/bin/fundprobe
systemctl daemon-reload
systemctl enable fundbot >/dev/null 2>&1
systemctl restart fundbot
echo
echo "fundbot installed and running in $(grep -q '^mode *= *"live"' $APP/config.toml && echo LIVE || echo PAPER) mode."
echo "  check     : fundprobe"
echo "  dashboard : funddesk        (funddesk --demo = made-up data)"
echo "  logs      : journalctl -u fundbot -f"
echo "  settings  : $APP/config.toml, then systemctl restart fundbot"
