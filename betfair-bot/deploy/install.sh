#!/usr/bin/env bash
# Install/update bfbot as systemd service `bfbot` in /opt/bfbot. Keeps config.toml, .env, certs/ and data/.
set -euo pipefail
APP=/opt/bfbot
export DEBIAN_FRONTEND=noninteractive
apt-get update -y >/dev/null && apt-get install -y python3 python3-venv python3-pip rsync openssl >/dev/null
id bfbot >/dev/null 2>&1 || useradd --system --create-home --shell /usr/sbin/nologin bfbot
mkdir -p "$APP"
rsync -a --exclude data --exclude data-demo --exclude config.toml --exclude .env --exclude certs ./ "$APP/"
[ -f "$APP/config.toml" ] || cp "$APP/config.example.toml" "$APP/config.toml"
[ -f "$APP/.env" ] || cp "$APP/.env.example" "$APP/.env"
chmod 600 "$APP/.env"
python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q "$APP"
chown -R bfbot:bfbot "$APP"
cp "$APP/deploy/bfbot.service" /etc/systemd/system/bfbot.service

cat > /usr/local/bin/bfdesk <<EOT
#!/usr/bin/env bash
# open the Betfair bot dashboard (q closes it; the bot keeps running). bfdesk --demo = made-up races.
if [ "\${1:-}" = "--demo" ]; then cd /tmp && exec sudo -u bfbot $APP/.venv/bin/bfbot run --demo -c $APP/config.toml; fi
exec sudo -u bfbot $APP/.venv/bin/bfbot tui -c $APP/config.toml
EOT
cat > /usr/local/bin/bfprobe <<EOT
#!/usr/bin/env bash
# check the Betfair login, balance and next races (places no bets)
cd $APP && exec sudo -u bfbot $APP/.venv/bin/bfbot probe -c $APP/config.toml "\$@"
EOT
cat > /usr/local/bin/bflogin <<'EOT'
#!/usr/bin/env bash
# save your Betfair app key, username and password to /opt/bfbot/.env and restart the bot
set -e
ENV=/opt/bfbot/.env
setv() { grep -v "^$1=" "$ENV" > "$ENV.tmp" || true; printf '%s=%s\n' "$1" "$2" >> "$ENV.tmp"; mv "$ENV.tmp" "$ENV"; }
read -rp "Betfair app key (the 1.0-Delay key is fine to start): " KEY
read -rp "Betfair username: " USER_
read -rsp "Betfair password (hidden): " PASS; echo
[ -n "$KEY" ] && [ -n "$USER_" ] && [ -n "$PASS" ] || { echo "all three are needed"; exit 1; }
setv BF_APP_KEY "$KEY"; setv BF_USERNAME "$USER_"; setv BF_PASSWORD "$PASS"
chown bfbot:bfbot "$ENV"; chmod 600 "$ENV"
systemctl restart bfbot
echo "saved, bot restarted. Now run: bfprobe"
EOT
cat > /usr/local/bin/bfcert <<'EOT'
#!/usr/bin/env bash
# make the certificate Betfair recommends for bots (optional). Upload the .crt on betfair.com afterwards.
set -e
D=/opt/bfbot/certs
mkdir -p "$D"
if [ ! -f "$D/client-2048.crt" ]; then
  openssl req -x509 -nodes -newkey rsa:2048 -days 730 -subj "/CN=bfbot" \
    -keyout "$D/client-2048.key" -out "$D/client-2048.crt" 2>/dev/null
fi
chown -R bfbot:bfbot "$D"; chmod 600 "$D/client-2048.key"
cp "$D/client-2048.crt" /root/client-2048.crt
echo "certificate ready: $D/client-2048.crt (copy also at /root/client-2048.crt for download)"
echo "1. In Termius open SFTP for this server and download /root/client-2048.crt to your phone"
echo "2. On betfair.com (desktop site): My Account > My Security > Automated Betting Program Access > Edit > upload it"
echo "3. systemctl restart bfbot && bfprobe   (should say 'certificate login')"
EOT
cat > /usr/local/bin/bflive <<'EOT'
#!/usr/bin/env bash
# switch between paper and REAL MONEY:  bflive on | bflive off
set -e
APP=/opt/bfbot
case "${1:-}" in
  on)
    echo "This lets the bot place REAL bets with your Betfair balance. Most pre-race trading loses money."
    read -rp "Type I_UNDERSTAND to continue: " A
    [ "$A" = "I_UNDERSTAND" ] || { echo "cancelled"; exit 1; }
    sed -i 's/^mode *=.*/mode = "live"/' $APP/config.toml
    grep -v '^LIVE_TRADING=' $APP/.env > $APP/.env.tmp || true; echo "LIVE_TRADING=I_UNDERSTAND" >> $APP/.env.tmp; mv $APP/.env.tmp $APP/.env
    chown bfbot:bfbot $APP/.env; chmod 600 $APP/.env ;;
  off)
    sed -i 's/^mode *=.*/mode = "paper"/' $APP/config.toml
    sed -i 's/^LIVE_TRADING=.*/LIVE_TRADING=/' $APP/.env ;;
  *) echo "usage: bflive on|off"; grep '^mode' $APP/config.toml; exit 1 ;;
esac
systemctl restart bfbot && echo "restarted. Check the top bar in bfdesk: PAPER or LIVE MONEY"
EOT
chmod +x /usr/local/bin/bfdesk /usr/local/bin/bfprobe /usr/local/bin/bflogin /usr/local/bin/bfcert /usr/local/bin/bflive
systemctl daemon-reload
systemctl enable bfbot >/dev/null 2>&1
systemctl restart bfbot
echo
echo "bfbot installed and running in PAPER mode (no real bets)."
grep -q '^BF_APP_KEY=.\+' "$APP/.env" || echo "  1st: run bflogin  (Betfair app key, username, password)"
echo "  check     : bfprobe"
echo "  dashboard : bfdesk          (bfdesk --demo = made-up races, no account needed)"
echo "  logs      : journalctl -u bfbot -f"
echo "  results   : $APP/data/trades.csv and races.csv"
echo "  settings  : $APP/config.toml, then systemctl restart bfbot"
echo "  real money: bflive on   (only after weeks of paper results you are happy with)"
