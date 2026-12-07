# fundbot: Hyperliquid funding-rate bot

Buys a coin on Hyperliquid **spot** and shorts the same amount on the Hyperliquid **perp**.
Price moves cancel out (the spot gains what the short loses and vice versa), and the short
collects the hourly **funding** that longs pay when the perp trades rich. This is the classic
"cash-and-carry" or "basis" trade. Runs 24/7 on the VPS. **Paper mode by default.**

![dashboard (demo data)](docs-dashboard-demo.png)

## Install on the VPS (one line, as root)

```bash
curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/main/funding-bot/deploy/bootstrap.sh | bash
```

Before the pull request is merged, install from the branch instead:

```bash
curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/claude/project-thread-v6q6y1/funding-bot/deploy/bootstrap.sh | BRANCH=claude/project-thread-v6q6y1 bash
```

It runs as its own systemd service `fundbot` in `/opt/fundbot` and does not touch
`liqhunter`, `pkarb` or `surebet`. Running it again updates the code and keeps your
`config.toml`, `.env` and paper history.

| command | what it does |
|---|---|
| `fundprobe` | checks Hyperliquid is reachable and prints the coins paying the most funding right now, with a verdict for each |
| `funddesk` | opens the dashboard (`q` closes it, the bot keeps running; `p` pauses new entries; `x` twice closes every pair) |
| `funddesk --demo` | dashboard with made-up data, to see what it looks like |
| `journalctl -u fundbot -f` | live log |

Paper trades, funding payments and state are in `/opt/fundbot/data/paper/`
(`trades.csv`, `funding.csv`, `state.json`).

## How it decides

Every minute it reads every perp and spot market. A coin qualifies only if it has a spot
market against USDC (Hyperliquid lists BTC, ETH, SOL etc. as `UBTC`, `UETH`, `USOL`; the bot
pairs them up and checks the prices agree).

* **Enter** when the *planned* rate is at least 10% APR. The plan is the average of the last
  24h and 3 days of funding, and never more than the current hour pays, because spikes fade
  fast. Fees and spreads on all four fills (about 0.3% in total) must be earned back within
  10 days, both books must be tight, and the spot market must have enough volume.
* **Size**: the bankroll is split into 3 slots. Each slot buys spot and puts 1/2 of that as
  margin on a 2x isolated short, so the short only gets liquidated if the price rises ~45%.
  On $250 that is about $55 per leg.
* **Collect** funding every hour (paper mode credits the real published rate).
* **Exit** after at least 48h if the last 8h of funding averaged under 3% APR, or at any time
  if the price gets near the short's liquidation price. In live mode a stop order sits on the
  exchange 70% of the way to liquidation in case the bot or VPS is down.
* **Rotate** out of the weakest pair if another coin pays at least 20% APR more and the
  extra pays back the switch.

All of these are in `config.toml` (`systemctl restart fundbot` after editing).

## What to honestly expect

* **Returns are modest.** Hyperliquid funding has a built-in floor of about 11% APR paid to
  shorts when the market is calm, so BTC/ETH-type coins usually pay around 10–11% a year.
  Popular alts can pay 20–60%+ when everyone is long, but that comes and goes within days.
  A realistic blended result is roughly **8–25% a year after fees**, lower in bear markets
  when funding goes flat or negative. On $250 that is about **$20–60 a year**.
* **Fees come first.** Every pair costs about 0.3% to open and close, so the P&L starts
  slightly negative and needs a few days of funding to turn positive.
* **Risks that remain even though price is hedged:**
  * Funding can turn negative (the short then pays). The bot exits, but not instantly.
  * A sharp pump can force the short closed (stop or liquidation) while you still hold the
    spot. The bot then sells the spot, but the two fills will not be at the same price.
  * Thin spot books on alts mean real slippage on bigger sizes.
  * `UBTC`/`UETH`/`USOL` are bridged tokens (Unit). If the bridge failed they could lose value
    while the short does not cover it.
  * Exchange or smart-contract risk on Hyperliquid itself.
* It is not risk-free and not a money printer: it is a slow, steady yield strategy.

## Going live (only after paper results look right)

1. On https://app.hyperliquid.xyz/API create an **API wallet** (it can trade but cannot withdraw).
2. Split your USDC between **Spot** and **Perps** on Hyperliquid yourself: about 2/3 in spot,
   1/3 in perps at 2x. API wallets are not allowed to move USDC between the two, so the bot
   cannot rebalance them for you; it skips an entry and logs why if either side is short.
3. Put the keys in `/opt/fundbot/.env`:
   ```
   HL_SECRET_KEY=0x...api wallet private key...
   HL_ACCOUNT_ADDRESS=0x...your main account address...
   FUNDBOT_CONFIRM_LIVE=yes
   ```
4. Set `mode = "live"` in `/opt/fundbot/config.toml`, run `fundprobe` (it shows both balances),
   then `systemctl restart fundbot`. The dashboard shows a red **LIVE** tag.

Without all three (mode, keys, `FUNDBOT_CONFIRM_LIVE=yes`) it stays in paper mode.
Live and paper keep separate histories (`data/live/`, `data/paper/`).

## Development

```bash
cd funding-bot
pip install -e '.[dev]'
pytest
fundbot run --demo        # dashboard with synthetic data, no network
fundbot probe             # real data
```
