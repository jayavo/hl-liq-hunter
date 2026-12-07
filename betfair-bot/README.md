# bfbot: Betfair Exchange pre-race trading bot

Runs 24/7 on the VPS, trades UK and Irish horse racing **before the off** on the Betfair Exchange, and
closes everything ~45 seconds before each race starts, so it never holds a bet while a race is running.
**Paper mode by default**: it reads real Betfair prices and pretends to trade, writing every pretend trade
to a file, so you can see how it would have done before risking a penny.

![dashboard in demo mode](docs-dashboard-demo.png)

## Read this first (honest bit)

* **Most people who trade pre-race prices lose money.** You are up against professional traders with
  faster connections, better software and years of data. Small edges disappear once you lose a few
  trades where the price runs against you. Treat the default strategy as a starting point to test, not a
  money machine.
* Betfair takes **5% commission on your net winnings per race** (the UK base rate). If you ever make over
  £25,000 profit in a year, Betfair's Expert Fee adds 20-40% on top.
* Paper results are optimistic: in paper mode the bot can't know its real place in the queue, and with
  the free (delayed) key the prices it sees are 1-180 seconds old. Expect real results to be worse.
* Betfair only allows logins from countries it accepts. **The VPS is in Amsterdam, and Betfair may refuse
  logins from the Netherlands** (`BETTING_RESTRICTED_LOCATION`). `bfprobe` tells you straight away. If it
  does, you'd need a UK VPS for this bot (the other bots can stay where they are).

## What you need (all doable from a phone)

1. **A Betfair account** (betfair.com) with ID verification done. Money in it only matters for live mode.
2. **An app key** (free to start):
   * In your phone's browser, log in at betfair.com.
   * Open the Betfair *Accounts API visualiser*:
     `https://apps.betfair.com/visualisers/api-ng-account-operations/` (it picks up your login).
   * Choose **createDeveloperAppKeys**, type any app name (not your username), press **Execute**.
     If it errors, you already have keys: choose **getDeveloperAppKeys** instead.
   * Copy the key marked **1.0-Delay**. This is the free *delayed* key: good enough for paper mode.
3. **Only for real money later: the live key.** Apply on Betfair's developer site (developer.betfair.com,
   "Live App Key" / API access form). It costs **£299 one-off**, taken from your Betfair balance, for
   personal use. The bot refuses to trade real money while it only sees delayed prices.
4. **Optional: a login certificate.** Betfair recommends certificate login for bots, and you need it if
   you have 2-step verification on. Run `bfcert` on the VPS and follow its three steps (download the file
   with Termius SFTP, upload it on betfair.com under *My Security > Automated Betting Program Access*).
   Without it the bot logs in with username and password, which works for most accounts.

## Install on the VPS (one line, as root)

```bash
curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/main/betfair-bot/deploy/bootstrap.sh | bash
```
Before the pull request is merged, add the branch:
```bash
curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/claude/project-thread-okq096/betfair-bot/deploy/bootstrap.sh | BRANCH=claude/project-thread-okq096 bash
```
It installs to `/opt/bfbot` as the `bfbot` systemd service (user `bfbot`) and leaves the other bots
alone. Run it again any time to update; your settings, login and results are kept.

Then:
```bash
bflogin      # paste app key, username, password (password is hidden as you type)
bfprobe      # checks login, balance, next races and whether your key is delayed
bfdesk       # the dashboard (q closes it, the bot keeps running)
```

## Commands

| command | what it does |
|---|---|
| `bfdesk` | dashboard. Keys: `p` pause new trades, `f` flatten (close all, stop new), `r` reload races, `q` quit |
| `bfdesk --demo` | made-up races so you can see it work without an account. Demo profit means nothing |
| `bfprobe` | login check, balance, next 10 races, delayed or live prices. Places no bets |
| `bflogin` | save or change the app key, username and password |
| `bfcert` | make the optional login certificate |
| `bflive on` / `bflive off` | switch real money on or off (asks you to type I_UNDERSTAND) |
| `journalctl -u bfbot -f` | live log |
| `systemctl restart bfbot` | restart after editing `/opt/bfbot/config.toml` |

Results: `/opt/bfbot/data/trades.csv` (every trade) and `races.csv` (profit per race after commission).
Optional Telegram messages per race: put `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in `/opt/bfbot/.env`.

## How it trades

* Every minute it lists the next GB/IE win markets. From **10 minutes before the off** it watches the
  nearest 3 races once a second (best 3 prices each side).
* **Entry**: a horse priced 2.0-8.0 with a 1-tick spread whose price has moved 2+ ticks in 20 seconds,
  *and* the money waiting in the queue leans the same way ("weight of money").
  Shortening: it **backs** at the best price. Drifting: it **lays**. Fill-or-kill, £5 by default.
* **Target**: straight away it puts a closing order 2 ticks better, sized to **green up** (same profit
  whichever horse wins).
* **Exit early** if the price moves 2 ticks against it, after 90 seconds, or 45 seconds before the off. It
  chases the price up to 3 ticks to get out. All unmatched orders lapse at the off.
* **Limits**: max 3 open trades, 6 trades per race, max £40 lay liability, and it stops opening trades for
  the day after a £25 loss. No new trades in the last 90 seconds.
* Paper fills: entries fill only if enough money is at that price; closing orders fill only once the
  price **trades through** them (strict). `[paper] fill = "touch"` is the optimistic version.
* Profit is settled per race from the real result, with commission taken off net winnings.

All of this is in `config.toml` with comments.

## Going live (real money)

Only after a few weeks of paper results you're happy with, and with the **live** app key:

1. `bflogin` and paste the live key.
2. `bflive on`, type `I_UNDERSTAND`.
3. `bfdesk` should show **LIVE MONEY** in red at the top, and your Betfair balance.

Live mode needs both `mode = "live"` in config.toml and `LIVE_TRADING=I_UNDERSTAND` in .env, and it stays
blocked while Betfair is sending delayed prices. Betfair's minimum stake is £1, so very small green-up
bets can't be placed: the bot logs these as a small leftover position.
`bflive off` goes back to paper at any time.

## Local run (no VPS)

```bash
pip install -e .
bfbot run --demo            # made-up races + dashboard
bfbot probe -c config.toml  # with BF_APP_KEY/BF_USERNAME/BF_PASSWORD in .env next to config.toml
pytest -q
```
