# Sure-bets: UK bookmaker arbitrage scanner

Scans UK bookmakers and betting exchanges for **sure bets** (arbs): prices that disagree enough that
backing every outcome, or backing at a bookie and laying on an exchange, wins whatever happens. It works
out the stake for each bookie and the profit after exchange commission, and shows them in a terminal
dashboard, with optional Telegram alerts to your phone.

**It never places a bet.** You place the legs yourself.

![dashboard (demo data)](docs-dashboard-demo.png)

## Read this first: "guaranteed" has conditions

- **Arbs are legal in the UK, but bookies don't like them.** Expect stakes to be limited ("gubbed") or
  accounts closed once you're spotted. Exchanges (Betfair, Smarkets, Matchbook) don't limit winners.
- **Odds move.** The profit is only locked in once *every* leg is matched at the shown price. If one leg
  is cut or rejected while the other is placed, you hold an ordinary bet. Place the leg most likely to move
  first (usually the soft bookie), then the rest.
- **Margins are thin.** Real arbs are usually 0.5 to 3%. Anything over ~10% is flagged red: it is almost
  always a stale or wrong price, and bookies can void "palpable errors" under their rules.
- **The data is not real-time.** Prices from The Odds API can be a minute or more old, and the free
  plan only lets this scanner check each sport a couple of times a day. Treat every hit as "go and check".
- Watch each bookie's rules on void legs, each-way, and different settlement (e.g. extra time).

## What it scans

- Data: [The Odds API](https://the-odds-api.com) `uk` region = 21 UK bookies (William Hill, Sky Bet,
  Paddy Power, Betfred, Coral, Ladbrokes, BetVictor, Betway, 888, Unibet, Boyle, Virgin, LiveScore Bet…)
  plus the Betfair, Smarkets and Matchbook exchanges, including exchange **lay** prices.
- Markets: match result (2-way and 3-way), and optionally over/under and handicaps.
- Arb types: **back-back** (best price on every outcome across books) and **back-lay** (back at a bookie,
  lay the same outcome on an exchange).
- Commission: exchange commission is taken off winnings before deciding something is an arb
  (Betfair 5%, Smarkets 2%, Matchbook 2% by default; set your real rate in `[commission]`).
- Stakes are rounded to whole pounds (`round_to`) so they look less like arb stakes, and the profit shown
  is the worst case after rounding.

### The math (`surebet/arb.py`, unit-tested)

| | Formula |
|---|---|
| Exchange odds after commission c | O_eff = 1 + (O − 1)(1 − c) |
| Back-back arb exists | S = Σ 1/O_eff_i < 1 |
| Stake on outcome i | total × (1/O_eff_i) / S, every outcome returns total / S |
| Back-lay lay stake | back × B_eff / (L − c) |
| Back-lay profit | lay × (1 − c) − back |

## API credits

Each odds call costs (markets × regions) credits; the sports list is free. With the free Starter plan
(500 credits/month) and the default 9 sports, `h2h`, `uk`, the scanner makes one call about every
1.5 hours, so each sport is checked roughly every 13 hours. That is enough to try it, not to catch
short-lived arbs. The 20K plan ($30/month) gives a call every ~2 minutes. The pacer spreads whatever
credits remain evenly until `quota_reset_day`, so it never runs dry mid-month. Fewer sports in
`config.toml` means each one is checked more often.

## Install on the VPS (one line, as root)

```bash
curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/main/sure-bets/deploy/bootstrap.sh | bash
```

Then:

1. Get a free API key from your phone: open https://the-odds-api.com, tap **Get API Key**, pick
   **Starter (free)**, enter your email. The key arrives by email.
2. `betkey YOUR_KEY`: saves it to `/opt/surebet/.env` and restarts the scanner.
3. `betprobe`: checks the key and prints any arbs for one sport (costs 1 credit).
   `betprobe --min -2` also shows near misses; `betprobe --sport basketball_nba` picks a sport.
4. `betdesk`: the dashboard. ↑/↓ pick an arb to see its bet slip, `s` scans the next sport now,
   `p` pauses, `q` closes the dashboard (the scanner keeps running). `betdesk --demo` shows made-up odds.

Runs as systemd service `surebet` (user `surebet`, `/opt/surebet`, dashboard port 8791). Logs:
`journalctl -u surebet -f`. Every arb found is appended to `/opt/surebet/data/arbs.csv`.

### Telegram alerts (optional)

1. In Telegram, message **@BotFather**, send `/newbot`, copy the token.
2. Send your new bot any message, then message **@userinfobot** to get your chat id.
3. `nano /opt/surebet/.env`, fill `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`, then `systemctl restart surebet`.

You get one message per arb at or above `[alerts] min_profit_pct` (default 1%), with every leg and stake.

### Only the bookies you have accounts with

Set `my_books` in `config.toml`, e.g. `my_books = ["williamhill", "skybet", "paddypower", "betfair_ex_uk", "smarkets"]`.
Bookie keys: https://the-odds-api.com/sports-odds-data/bookmaker-apis.html

## Run locally

```bash
pip install -e ".[dev]"
surebet run --demo        # made-up odds, no key needed
pytest
```
