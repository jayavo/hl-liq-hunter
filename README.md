# Liquidation Desk for Hyperliquid

A bot that runs 24/7 on a VPS, maps where leveraged money on Hyperliquid gets liquidated, waits for a
cascade to burn out, and then fades the move. It has a full-screen terminal dashboard.

It starts in **paper mode**: it trades a simulated $250 account and sends no real orders until you turn
live mode on (see "Going live").

Also in this repo: [`sure-bets/`](sure-bets/README.md), a UK bookmaker sure-bet (arbitrage) scanner (alerts only).

## How it works

Hyperliquid runs its own liquidations, so the bot does not liquidate anyone. It trades around them:

1. **Find positions.** It collects wallet addresses from the public trade stream (every trade lists buyer
   and seller) and the public leaderboard. Then it polls each wallet's `clearinghouseState`, which gives
   every position's exact `liquidationPx`. Positions near liquidation get polled every 20s and the rest
   every 5 min, within Hyperliquid's rate limit.
2. **Map clusters.** For each coin it finds the densest 1% band of liquidation prices below price (longs)
   and above price (shorts).
3. **Detect liquidations.** Hyperliquid liquidates on mark price, so when the mark crosses a tracked
   position's liq price, that position counts as liquidated. The wallet is then re-polled to pick up any
   partial remainder.
4. **Gate, size and fade** using the desk's math below. It never enters while a cascade is still running.
5. **Exit** on take-profit, stop-loss or a time limit. In live mode the TP and SL also rest on the exchange
   as reduce-only trigger orders, so a position is protected even if the VPS dies.

### The math (in `liqhunter/liqmath.py`, unit-tested against the published examples)

| | Formula | Example from the spec |
|---|---|---|
| Liq price (isolated, mmr 0.50%) | long = entry × (1 − 1/lev + mmr), short = entry × (1 + 1/lev − mmr) | 20x long 241.24 → 230.38 |
| Pull | cluster $M ÷ (distance % × book depth $M) | 41.7 ÷ (3.44 × 6.02) = 2.01 |
| Burn | liquidated $ ÷ cluster $ | 36.9 ÷ 41.7 = 0.88 |
| Gate | burn ≥ 0.80 **and** liq rate ≤ 25% of the cascade's peak | |
| Size | equity × 2% × tier (0.5 under burn 0.85, 1 above, 1.5 above on $20M+ clusters) | $2,094.82 × 2% × 1.5 = $62.84 |

**Sizing note:** on a $250 account, 2% is $5, which is under Hyperliquid's $10 minimum order. So by default
`size_is_margin = true` treats the size as margin at 5x isolated leverage ($5 → $25 notional). Set it to
`false` to treat the size as notional, which only works on bigger accounts.

### Outcomes

Each armed cluster ends as one of:
- **fade**: the gate passed and the bot traded (or recorded why it could not, such as max positions)
- **skip**: a cascade started but stalled before the gate passed
- **pulled**: price ran away from the cluster, or the cluster dissolved, before it was hit

## The dashboard

![dashboard in demo mode](docs/dashboard-demo.png)

WALLET · LIQ MATH · CASCADE METER · OUTCOMES + EQUITY TODAY · THE LIQUIDATION MAP (time × price heatmap) ·
CHART (1m candles, book depth, live liq bands) · CLUSTER BOARD (8 coins ranked by pull) · LEVERAGE STACK ·
DECISION TRACE (map, pull, burn, gate, size, order, close) · POSITIONS + TRADES · LOG

Keys: `1`–`8` focus a coin (alphabetical), `0` auto-focus the top pull, `p` pause or resume entries,
`f` `f` flatten all bot positions, `q` quit the dashboard.

## Quick start (any machine with Python 3.10+)

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
cp config.example.toml config.toml

liqhunter run --demo     # synthetic market, no network: watch the desk work
liqhunter run            # real Hyperliquid data, paper trading, dashboard in the same window
```

## Running 24/7 on a VPS

Any small Ubuntu or Debian VPS works (1 vCPU and 1 GB RAM is enough). A VPS close to Hyperliquid's API
(Tokyo is common) lowers latency. Pick one of these:

**systemd (recommended)**
```bash
scp -r hl-liq-hunter you@vps:~ && ssh you@vps
cd hl-liq-hunter && sudo bash deploy/install.sh
sudo -u liqhunter /opt/liqhunter/.venv/bin/liqhunter tui -c /opt/liqhunter/config.toml   # attach the dashboard
journalctl -u liqhunter -f                                                                # logs
```
The engine runs headless under systemd and restarts itself on crash or reboot. `liqhunter tui` attaches the
dashboard over a local-only port (127.0.0.1:8787), so you can close it and reattach any time.

**Docker**
```bash
cp config.example.toml config.toml && cp .env.example .env && chmod 600 .env
docker compose up -d --build
docker compose exec liqhunter liqhunter tui -c /app/config.toml
```

## Going live

1. In the Hyperliquid app, open **More → API** and create an **API wallet**. It can place orders but
   cannot withdraw. Fund your main account.
2. Put its key and your main account address in `.env`:
   `HL_SECRET_KEY=...`, `HL_ACCOUNT_ADDRESS=...`
3. Optional but recommended: run on testnet first with `testnet = true` in `config.toml`.
4. Turn on both latches in `.env`: `LIQHUNTER_MODE=live` and `LIQHUNTER_CONFIRM_LIVE=yes`. Then restart.

## Safety rails

- Paper mode by default. Live mode needs the key, the account, `LIQHUNTER_MODE=live` **and** `LIQHUNTER_CONFIRM_LIVE=yes`.
- Keys come only from the environment. `.env`, `config.toml` and `data/` are git-ignored.
- Every trade has a stop. Live trades get exchange-side TP and SL triggers. If a trigger cannot be placed,
  the position is closed right away.
- Hard caps: max notional per trade, max open positions, one position per coin, per-coin cooldown, isolated leverage.
- Daily loss limit: flattens and stops new entries for the rest of the UTC day.
- Kill switch: `touch data/KILL` flattens everything and halts. Delete the file and press `p` to resume.
- Rate limiting stays under Hyperliquid's per-IP budget, and the websocket reconnects with backoff.

## Layout

```
liqhunter/
  liqmath.py   desk formulas, bands, rounding (pure)
  hlapi.py     rate-limited /info client and self-healing websocket
  tracker.py   address discovery, position tracking, liquidation inference
  strategy.py  per-coin cascade state machine and decision trace
  executor.py  paper and live executors (official hyperliquid-python-sdk)
  engine.py    orchestration, risk, ledger, status API
  tui.py       the dashboard (Textual)
  demo.py      synthetic market for --demo
tests/         unit and end-to-end paper tests
deploy/        systemd unit and VPS install script
```

This is trading software that can lose money. Run it in paper mode until you trust its numbers.
