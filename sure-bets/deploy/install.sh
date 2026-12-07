#!/usr/bin/env bash
# Install/update surebet as systemd service `surebet` in /opt/surebet. Keeps config.toml, .env and data/.
set -euo pipefail
APP=/opt/surebet
export DEBIAN_FRONTEND=noninteractive
apt-get update -y >/dev/null && apt-get install -y python3 python3-venv python3-pip rsync >/dev/null
id surebet >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin surebet
mkdir -p "$APP"
rsync -a --exclude data --exclude config.toml --exclude .env ./ "$APP/"
[ -f "$APP/config.toml" ] || cp "$APP/config.example.toml" "$APP/config.toml"
[ -f "$APP/.env" ] || cp "$APP/.env.example" "$APP/.env"
chmod 600 "$APP/.env"
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q "$APP"
chown -R surebet:surebet "$APP"
cp "$APP/deploy/surebet.service" /etc/systemd/system/surebet.service
cat > /usr/local/bin/betdesk <<EOT
#!/usr/bin/env bash
# open the sure-bet dashboard (q closes it; the scanner keeps running). betdesk --demo shows made-up odds.
if [ "\${1:-}" = "--demo" ]; then cd /tmp && exec sudo -u surebet $APP/.venv/bin/surebet run --demo -c $APP/config.toml; fi
exec sudo -u surebet $APP/.venv/bin/surebet tui -c $APP/config.toml
EOT
cat > /usr/local/bin/betprobe <<EOT
#!/usr/bin/env bash
# check the odds API key works and print arbs for one sport (uses 1 credit). Try: betprobe --min -2
cd $APP && exec sudo -u surebet $APP/.venv/bin/surebet probe -c $APP/config.toml "\$@"
EOT
cat > /usr/local/bin/betkey <<EOT
#!/usr/bin/env bash
# save your The Odds API key and restart the scanner:  betkey abc123...
set -e
[ -n "\${1:-}" ] || { echo "usage: betkey YOUR_ODDS_API_KEY  (free key: https://the-odds-api.com)"; exit 1; }
if grep -q '^ODDS_API_KEY=' $APP/.env; then sed -i "s|^ODDS_API_KEY=.*|ODDS_API_KEY=\$1|" $APP/.env; else echo "ODDS_API_KEY=\$1" >> $APP/.env; fi
systemctl restart surebet && echo "key saved, scanner restarted. Now run: betprobe"
EOT
chmod +x /usr/local/bin/betdesk /usr/local/bin/betprobe /usr/local/bin/betkey
systemctl daemon-reload
systemctl enable surebet >/dev/null 2>&1
systemctl restart surebet
echo
echo "surebet installed and running (alerts only: it never places bets)."
grep -q '^ODDS_API_KEY=.\+' "$APP/.env" || echo "  1st: get a free key at https://the-odds-api.com then run: betkey YOUR_KEY"
echo "  check     : betprobe"
echo "  dashboard : betdesk        (betdesk --demo = made-up odds)"
echo "  logs      : journalctl -u surebet -f"
echo "  settings  : $APP/config.toml, then systemctl restart surebet"
