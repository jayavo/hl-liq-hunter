# pk-arb: Polymarket × Kalshi arbitrage scanner (paper only)

Finds the same yes/no question listed on both Polymarket and Kalshi and checks whether
buying **YES on one + NO on the other** costs less than the $1 that one of them must pay out,
**after both venues' taker fees**, using the live order books (not just the headline price).
It paper-trades what it finds into a ledger that keeps the money locked until the markets
resolve, so you can see what this strategy would really have done with about £250.

![dashboard (demo data)](docs-dashboard-demo.png)

## Read this first

* **UK residents cannot legally trade either venue.** Kalshi lists the United Kingdom as a
  restricted jurisdiction in its Member Agreement. Polymarket's own geoblock list puts the UK
  (GB) on **close-only, on the website and the API**. Using a VPS or VPN in another country
  to get round that breaks both venues' terms, and they can freeze accounts and funds.
  **This bot therefore has no live-trading code at all.** It only reads public market data.
* **Real arbs are small.** After fees (Kalshi ~7%·p·(1−p) per contract, rounded up to the
  cent; Polymarket 0–7%·p·(1−p) by category) most gaps disappear. What is left is usually
  1–3% on a few hundred dollars of depth, and bots with faster connections take it first.
* **Your money is locked until the market resolves**, often weeks or months. 2% over
  6 months is about 4% a year, less than a savings account. The dashboard shows APR so this
  is visible; `min_apr_pct` skips the worst of it.
* **"Same question" is not always the same contract.** Each venue settles by its own
  rules (source, deadline, "by" vs "on", ties, cancellations). If they settle differently
  you can **lose both legs**. Auto-matches (marked `~`) are title guesses; confirm a pair in
  `pairs.toml` only after reading both rulebooks. The paper ledger assumes both settle the
  same way, so it is optimistic.

## Commands

```
pkarb run --demo      # synthetic data, no network: see the desk work
pkarb probe           # can this machine reach both APIs? prints the best current pairs
pkarb run             # scanner + dashboard in one terminal
pkarb run --headless  # scanner only (systemd)
pkarb tui             # attach the dashboard to the running scanner
```

Dashboard keys: `p` pause/resume paper entries, `r` re-download catalogs, `q` quit
(the service keeps running). Under 110 columns wide (a phone) it switches to a one-column
layout.

## VPS install (Ubuntu, as root)

```
nohup bash -c 'curl -fsSL https://raw.githubusercontent.com/jayavo/hl-liq-hunter/main/pk-arb/deploy/bootstrap.sh | bash' > /root/pkarb-install.log 2>&1 &
```

Runs as systemd service `pkarb` from `/opt/pkarb`, on status port 8790, separate from
`liqhunter`. Then: `arbdesk` (dashboard), `arbprobe` (API check),
`journalctl -u pkarb -f` (logs). Opportunities are logged to
`/opt/pkarb/data/opportunities.csv`, the paper ledger to `/opt/pkarb/data/ledger.json`.

## How it works

1. Every 5 min: download all open Kalshi markets (events API) and all binary Polymarket
   markets (Gamma API).
2. Match them: IDF-weighted word overlap, numbers (thresholds, dates) must agree, close
   dates within 10 days. Hand-confirmed and blocked pairs come from `pairs.toml`.
3. Every 20 s: for confirmed pairs and pairs whose listing prices are close to or under $1,
   fetch both order books and walk them level by level while each extra pair still pays
   after fees (`pkarb/arb.py`).
4. If net edge ≥ `min_edge_pct`, APR ≥ `min_apr_pct` and there is enough paper cash, open a
   paper position (max `max_per_arb_pct` of bankroll). It settles at $1/pair a day after the
   later close date.
