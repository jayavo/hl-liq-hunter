"""CLI.

  fundbot run               engine + dashboard in one process
  fundbot run --headless    engine only (systemd); attach the dashboard with `fundbot tui`
  fundbot run --demo        made-up market data, no network, separate data folder
  fundbot tui               attach the dashboard to the running engine
  fundbot probe             one-off: reach Hyperliquid, list spot+perp pairs ranked by funding
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
import urllib.request

from .config import load_config
from .engine import Engine, make_executor, setup_logging


def _attach(port: int):
    base = f"http://127.0.0.1:{port}"

    async def provider():
        def get():
            with urllib.request.urlopen(base + "/state", timeout=3) as r:
                return json.loads(r.read())
        return await asyncio.to_thread(get)

    async def control(action: str):
        def post():
            req = urllib.request.Request(f"{base}/control?action={action}", method="POST", data=b"")
            urllib.request.urlopen(req, timeout=60).read()
        await asyncio.to_thread(post)

    return provider, control


async def _run(args) -> None:
    cfg = load_config(args.config)
    if args.demo:
        cfg.data_dir = cfg.data_dir.rstrip("/") + "-demo"
        cfg.scan.cycle_s = 3
        cfg.scan.history_every_s = 30
        cfg.exit.min_hold_h = 0.01
        cfg.status_port += 1
    ring = setup_logging(cfg.data_dir, to_stderr=args.headless)
    eng = Engine(cfg, ring, demo=args.demo)
    if args.headless:
        await eng.run()
        return
    from .tui import FundDesk

    async def provider():
        return eng.snapshot()

    task = asyncio.create_task(eng.run())
    try:
        await FundDesk(provider, eng.control).run_async()
    finally:
        eng.stop.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 5)


async def _tui(args) -> None:
    cfg = load_config(args.config)
    from .tui import FundDesk
    provider, control = _attach(cfg.status_port)
    await FundDesk(provider, control, attached=True).run_async()


async def _probe(args) -> None:
    from .hl import Info
    from .market import apr, build_pairs, spread_pct
    from .strategy import price_in, screen, slot_notional

    cfg = load_config(args.config)
    info = Info(cfg.api_url)
    t = time.time()
    try:
        (pm, pc), (sm, sc) = await asyncio.gather(info.perps(), info.spots())
    except Exception as e:  # noqa: BLE001
        print(f"Hyperliquid FAILED: {e}")
        await info.close()
        sys.exit(1)
    pairs = build_pairs(pm, pc, sm, sc, cfg.scan.spot_alias, cfg.entry.max_price_gap_pct)
    print(f"Hyperliquid OK ({time.time() - t:.1f}s): {len(pm['universe'])} perps, {len(sm['universe'])} spot pairs, "
          f"{len(pairs)} coins have both a USDC spot market and a perp\n")
    notional = slot_notional(cfg, cfg.capital.start_usd)
    now_ms = int(time.time() * 1000)
    ranked = sorted(pairs.values(), key=lambda p: -p.funding_hr)
    print(f"{'coin':<10}{'spot':<9}{'now':>7}{'24h':>7}{'3d':>7}{'plan':>7}{'spread':>8}{'b/even':>8}{'spot vol':>11}  verdict")
    for p in ranked[: args.n]:
        h = await info.funding_history(p.coin, now_ms - 74 * 3_600_000)
        c = screen(cfg, p, h, now_ms, notional)
        try:
            sb, pb = await asyncio.gather(info.book(p.spot_name), info.book(p.coin))
            price_in(cfg, c, spread_pct(sb), spread_pct(pb))
            spr = f"{spread_pct(sb):.2f}%"
        except Exception:  # noqa: BLE001
            spr = "?"
        be = "-" if c.breakeven_h in (None, float("inf")) else f"{c.breakeven_h:.0f}h"
        f = lambda r: "-" if r is None else f"{apr(r):.0f}%"
        print(f"{p.coin:<10}{p.spot_token:<9}{p.now_apr:>6.0f}%{f(c.a24):>7}{f(c.a72):>7}{c.exp_apr:>6.0f}%{spr:>8}"
              f"{be:>8}{p.spot_vol_usd / 1e6:>10.1f}M  {'WOULD ENTER' if c.ok else ', '.join(c.reasons)}")
    print(f"\nAPRs are funding paid to the short, per year. Each slot is ~${notional:,.0f} per leg "
          f"({cfg.capital.max_positions} slots, {cfg.capital.leverage}x short).")
    await info.close()
    ex, warn = make_executor(cfg)
    if warn:
        print(f"\nlive check: {warn}")
    elif ex.mode == "live":
        b = await ex.balances()
        print(f"\nlive account OK: spot USDC {b.get('USDC', 0):.2f}, perp account {b['perp_value']:.2f} "
              f"(free {b['perp_free']:.2f})")
    else:
        print("\nmode: PAPER (no orders are sent)")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="fundbot", description="Hyperliquid funding-rate (cash-and-carry) bot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("-c", "--config", default="config.toml")
    r.add_argument("--headless", action="store_true")
    r.add_argument("--demo", action="store_true")
    t = sub.add_parser("tui")
    t.add_argument("-c", "--config", default="config.toml")
    p = sub.add_parser("probe")
    p.add_argument("-c", "--config", default="config.toml")
    p.add_argument("-n", type=int, default=15)
    args = ap.parse_args(argv)
    fn = {"run": _run, "tui": _tui, "probe": _probe}[args.cmd]
    try:
        asyncio.run(fn(args))
    except KeyboardInterrupt:
        pass
    except ValueError as e:
        print(f"config error: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
