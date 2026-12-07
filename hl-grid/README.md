# hl-grid: Hyperliquid grid / market-making bot

A bot that runs 24/7 on the VPS, keeps a ladder of buy orders below the price and sell orders above it on
one Hyperliquid perp, and earns the gap between them each time the price wobbles back and forth.
It has a terminal dashboard (`griddesk`) and a backtest command (`gridprobe`).

It starts in **paper mode**: orders are simulated against the real Hyperliquid trade stream and no real
order is sent until you set `mode = "live"`.

![dashboard in demo mode](docs-dashboard-demo.png)

## Install on the VPS (one line, as root)

```bash
curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/main/hl-grid/deploy/bootstrap.sh | bash
```

Before the pull request is merged, install from the branch instead:

```bash
curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/claude/project-thread-nvt1eq/hl-grid/deploy/bootstrap.sh | BRANCH=claude/project-thread-nvt1eq bash
```

On a phone (Termius), iOS can drop the SSH session when you switch apps, so you can run it as
`nohup bash -c "curl -fsSL ... | bash" > /root/hlgrid-install.log 2>&1 &` and check the log afterwards.

It installs to `/opt/hlgrid` as the systemd service `hlgrid`, next to the other bots, without touching them.

| Command | What it does |
|---|---|
| `griddesk` | open the dashboard (q closes it, the bot keeps running) |
| `gridprobe BTC ETH SOL HYPE` | check the API from the VPS and backtest your settings on each coin's last ~3 days |
| `journalctl -u hlgrid -f` | live log |
| `nano /opt/hlgrid/config.toml` then `systemctl restart hlgrid` | change settings |

Dashboard keys: **p** pause/resume (pausing cancels the grid and closes the position), **c** re-centre the
grid on the current price, **a** re-arm now (skip the cooldown or the daily-loss halt), **q** quit.

## How it works

1. **Arm.** When the price has moved less than `trend_max_pct` (1.2%) over the last hour, the bot centres a
   grid on the current price: `levels_per_side` (6) levels each side, `spacing_pct` (0.35%) apart, `order_usd`
   ($20) each.
2. **Trade the chop.** Every level below the price rests a buy and every level above rests a sell, with one
   empty level in the middle. When a buy fills, a sell appears one level above it, and the reverse. Each
   buy-then-sell pair earns one spacing minus two maker fees: about **$0.064** with the defaults.
   Orders are post-only, so they always pay the maker fee (0.015%), never the taker fee.
3. **Inventory limit.** The position can never be more than `levels_per_side` levels long or short
   ($120 with the defaults), because there are no more orders past the edge.
4. **Stop-out.** If the price runs `stop_beyond_levels` past the last level, the bot cancels everything,
   closes the position at market (taker fee plus slippage), waits `cooldown_min` (30 min) and re-arms around
   the new price once the trend filter allows.
5. **Daily limit.** If the day (UTC) is down `max_daily_loss_usd` ($12), it closes everything and waits for
   the next UTC day.
6. **Funding** is charged on paper positions every hour at Hyperliquid's current rate.

**Paper fills are conservative:** a resting buy only counts as filled when a real trade prints *below* its
price (`fill_rule = "through"`), which assumes we are last in the queue. Set `"touch"` for the optimistic
version.

## The honest part: where grids lose money

A grid wins in sideways markets and **loses in trends**. When the price walks straight down through all
six buys, the bot holds the most inventory at the worst prices, and the stop-out locks in that loss.

With the defaults, one round trip earns about **$0.06** and a full stop-out costs about **$1.60**, so
**one stop-out wipes out about 25 round trips.** The dashboard's RISK panel shows this ratio live.
The trend filter and cooldown reduce how often this happens; they do not stop it.

Other things to know:
- Paper results flatter real trading a little: there is no queue modelling beyond the "through" rule, and
  the real exchange can reject or skip orders.
- A good few days in the backtest means little. One trending day can erase a week of chop.
- Wider spacing means fewer trips but each one earns more, and stops are further away. Run
  `gridprobe` with a few settings and coins before changing anything.
- Expect small numbers. On $250 with $20 levels, a good choppy day might make a few dollars and a bad trending
  day loses up to the $12 daily limit.

## Going live (only after a good paper run)

1. On app.hyperliquid.xyz go to **More → API**, create an **API wallet** (agent). It can trade but cannot
   withdraw. Copy its private key.
2. `nano /opt/hlgrid/.env` and fill in `HL_SECRET_KEY` (the agent key) and `HL_ACCOUNT_ADDRESS` (your main
   wallet address, which holds the USDC).
3. In `/opt/hlgrid/config.toml` set `mode = "live"`, then `systemctl restart hlgrid`.

In live mode:
- grid orders are post-only (ALO) limit orders, reconciled every `live_poll_s` (3 s) against the exchange;
- two **reduce-only stop-market orders rest on the exchange** at the range edges, sized for the full
  inventory, so the position is closed even if the VPS or the bot dies. The dashboard shows
  `NO EXCHANGE STOP` in red if they could not be placed;
- on start the bot cancels its old orders on that coin and closes any leftover position, and on a clean stop
  (`systemctl stop hlgrid`) it cancels everything and closes the position.

The live code follows the official `hyperliquid-python-sdk`, but it has not yet been run against the real
exchange. Start with one coin and the minimum order size, and watch the first few fills.

## Settings (`config.toml`)

| Key | Default | Meaning |
|---|---|---|
| `mode` | `"paper"` | `"paper"` or `"live"` |
| `grid.coin` | `"ETH"` | any Hyperliquid perp |
| `grid.levels_per_side` | 6 | orders each side, also the inventory cap |
| `grid.spacing_pct` | 0.35 | gap between levels; must beat 2 × maker fee |
| `grid.order_usd` | 20 | notional per level (Hyperliquid minimum $10) |
| `grid.stop_beyond_levels` | 1 | stop-out distance past the last level, in spacings |
| `risk.cooldown_min` | 30 | wait after a stop-out |
| `risk.trend_window_min` / `trend_max_pct` | 60 / 1.2 | don't arm if price moved more than this |
| `risk.max_daily_loss_usd` | 12 | halt for the UTC day |
| `risk.leverage` | 3 | cross leverage set in live mode |
| `fees.maker_pct` / `taker_pct` | 0.015 / 0.045 | Hyperliquid base tier |
| `paper.start_equity` | 250 | paper account size |
| `status_port` | 8795 | local port the dashboard reads |

## Local / Windows

```bash
cd hl-grid && pip install . && hlgrid run --demo     # synthetic market, no network
hlgrid run                                           # paper on live data, dashboard in the same window
python -m pytest                                     # tests (pip install .[dev] first)
```
