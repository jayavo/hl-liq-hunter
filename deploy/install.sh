#!/usr/bin/env bash
# One-shot VPS install (Ubuntu/Debian). Run as root from the project folder: sudo bash deploy/install.sh
set -euo pipefail
APP=/opt/liqhunter
export DEBIAN_FRONTEND=noninteractive
apt-get update -y && apt-get install -y python3 python3-venv python3-pip rsync
id liqhunter >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin liqhunter
mkdir -p "$APP"
rsync -a --exclude data --exclude .env --exclude config.toml ./ "$APP/"
[ -f "$APP/config.toml" ] || cp "$APP/config.example.toml" "$APP/config.toml"
[ -f "$APP/.env" ] || cp "$APP/.env.example" "$APP/.env"
chmod 600 "$APP/.env"
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q "$APP"
chown -R liqhunter:liqhunter "$APP"
cp "$APP/deploy/liqhunter.service" /etc/systemd/system/liqhunter.service
cp "$APP/deploy/liqhunter-update.service" "$APP/deploy/liqhunter-update.timer" /etc/systemd/system/
git -C . rev-parse HEAD > "$APP/.deployed" 2>/dev/null || true
cat > /usr/local/bin/liqdesk <<EOT
#!/usr/bin/env bash
# open the dashboard (q to close it; the bot keeps running)
exec sudo -u liqhunter $APP/.venv/bin/liqhunter tui -c $APP/config.toml
EOT
chmod +x /usr/local/bin/liqdesk
systemctl daemon-reload
systemctl enable --now liqhunter
systemctl enable --now liqhunter-update.timer
echo
echo "Installed. Engine is running in PAPER mode."
echo "  dashboard : liqdesk"
echo "  logs      : journalctl -u liqhunter -f"
echo "  updates   : automatic every 10 min from GitHub (journalctl -u liqhunter-update)"
echo "  edit      : $APP/config.toml and $APP/.env, then systemctl restart liqhunter"
