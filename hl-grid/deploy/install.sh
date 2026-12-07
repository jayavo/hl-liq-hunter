#!/usr/bin/env bash
# Install/update hl-grid as systemd service `hlgrid` in /opt/hlgrid. Keeps config.toml, .env and data/.
set -euo pipefail
APP=/opt/hlgrid
export DEBIAN_FRONTEND=noninteractive
apt-get update -y >/dev/null && apt-get install -y python3 python3-venv python3-pip rsync >/dev/null
id hlgrid >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin hlgrid
mkdir -p "$APP"
rsync -a --exclude data --exclude config.toml --exclude .env ./ "$APP/"
[ -f "$APP/config.toml" ] || cp "$APP/config.example.toml" "$APP/config.toml"
[ -f "$APP/.env" ] || cp "$APP/.env.example" "$APP/.env"
chmod 600 "$APP/.env"
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q "$APP"
chown -R hlgrid:hlgrid "$APP"
cp "$APP/deploy/hlgrid.service" /etc/systemd/system/hlgrid.service
cat > /usr/local/bin/griddesk <<EOT
#!/usr/bin/env bash
# open the grid dashboard (q closes it; the bot keeps running)
exec sudo -u hlgrid $APP/.venv/bin/hlgrid tui -c $APP/config.toml
EOT
cat > /usr/local/bin/gridprobe <<EOT
#!/usr/bin/env bash
# check the Hyperliquid API from this server and backtest the grid on recent candles, e.g. gridprobe BTC ETH SOL HYPE
cd $APP && exec sudo -u hlgrid $APP/.venv/bin/hlgrid probe -c $APP/config.toml "\$@"
EOT
chmod +x /usr/local/bin/griddesk /usr/local/bin/gridprobe
systemctl daemon-reload
systemctl enable hlgrid >/dev/null 2>&1
systemctl restart hlgrid
echo
echo "hl-grid installed and running in $(grep -E '^mode' $APP/config.toml | cut -d'"' -f2 | tr a-z A-Z) mode."
echo "  dashboard : griddesk"
echo "  backtest  : gridprobe BTC ETH SOL HYPE"
echo "  logs      : journalctl -u hlgrid -f"
echo "  settings  : $APP/config.toml, then systemctl restart hlgrid"
