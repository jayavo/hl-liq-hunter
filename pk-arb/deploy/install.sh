#!/usr/bin/env bash
# Install/update pk-arb as systemd service `pkarb` in /opt/pkarb. Keeps config.toml, pairs.toml and data/.
set -euo pipefail
APP=/opt/pkarb
export DEBIAN_FRONTEND=noninteractive
apt-get update -y >/dev/null && apt-get install -y python3 python3-venv python3-pip rsync >/dev/null
id pkarb >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin pkarb
mkdir -p "$APP"
rsync -a --exclude data --exclude config.toml --exclude pairs.toml --exclude .env ./ "$APP/"
[ -f "$APP/config.toml" ] || cp "$APP/config.example.toml" "$APP/config.toml"
[ -f "$APP/pairs.toml" ] || cp "$APP/pairs.example.toml" "$APP/pairs.toml"
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q "$APP"
chown -R pkarb:pkarb "$APP"
cp "$APP/deploy/pkarb.service" /etc/systemd/system/pkarb.service
cat > /usr/local/bin/arbdesk <<EOT
#!/usr/bin/env bash
# open the arb dashboard (q closes it; the scanner keeps running)
exec sudo -u pkarb $APP/.venv/bin/pkarb tui -c $APP/config.toml
EOT
cat > /usr/local/bin/arbprobe <<EOT
#!/usr/bin/env bash
# one-off check that both APIs answer from this server, with the best current pairs
cd $APP && exec sudo -u pkarb $APP/.venv/bin/pkarb probe -c $APP/config.toml "\$@"
EOT
chmod +x /usr/local/bin/arbdesk /usr/local/bin/arbprobe
systemctl daemon-reload
systemctl enable pkarb >/dev/null 2>&1
systemctl restart pkarb
echo
echo "pk-arb installed and running in PAPER mode (scanner only, no live trading code)."
echo "  dashboard : arbdesk"
echo "  API check : arbprobe"
echo "  logs      : journalctl -u pkarb -f"
echo "  settings  : $APP/config.toml and $APP/pairs.toml, then systemctl restart pkarb"
