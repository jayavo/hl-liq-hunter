"""CLI.

  hlgrid run               engine + dashboard in one process
  hlgrid run --headless    engine only, for systemd; attach the dashboard with `hlgrid tui`
  hlgrid run --demo        synthetic market, no network, paper only
  hlgrid tui               attach the dashboard to a running headless engine
  hlgrid probe [COINS..]   check the API from this machine and backtest the grid on recent 1m candles
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import signal
import sys
import time
import urllib.request

from .config import load_config
from .engine import Engine, setup_logging


def _attach_funcs(port: int):
    base = f"http://127.0.0.1:{port}"

    async def provider():
        def get():
            with urllib.request.urlopen(base + "/state", timeout=3) as r:
                return json.loads(r.read())
        return await asyncio.to_thread(get)

    async def control(action: str):
        def post():
            req = urllib.request.Request(f"{base}/control?action={action}", method="POST", data=b"")
            urllib.request.urlopen(req, timeout=30).read()
        await asyncio.to_thread(post)

    return provider, control


async def _run(args) -> None:
    cfg = load_config(args.config)
    if args.demo:
        cfg.data_dir = cfg.data_dir.rstrip("/") + "-demo"
        cfg.status_port += 1
        cfg.risk.cooldown_min = min(cfg.risk.cooldown_min, 2)
    ring = setup_logging(cfg.data_dir, to_stderr=args.headless)
    eng = Engine(cfg, ring, demo=args.demo)
    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError):
        loop.add_signal_handler(signal.SIGTERM, eng.stop.set)
    if args.headless:
        await eng.run()
        return
    from .tui import GridDesk

    async def provider():
        return eng.snapshot()

    task = asyncio.create_task(eng.run())
    try:
        await GridDesk(provider, eng.control).run_async()
    finally:
        eng.stop.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 20)


async def _tui(args) -> None:
    cfg = load_config(args.config)
    from .tui import GridDesk
    provider, control = _attach_funcs(cfg.status_port)
    await GridDesk(provider, control, attached=True).run_async()


async def _probe(args) -> None:
    from .grid import backtest
    from .hlapi import InfoClient
    cfg = load_config(args.config)
    g, r, f = cfg.grid, cfg.risk, cfg.fees
    coins = [c.upper() if not c.startswith("k") else c for c in (args.coins or [g.coin])]
    info = InfoClient(cfg.api_url, 600)
    try:
        t = time.time()
        try:
            meta, ctxs = await info.meta_and_ctxs()
        except Exception as e:  # noqa: BLE001
            print(f"Hyperliquid API  FAILED: {e}")
            return
        print(f"Hyperliquid API  OK ({(time.time() - t) * 1000:.0f} ms), {len(meta['universe'])} perps")
        uni = {a["name"]: (a, c) for a, c in zip(meta["universe"], ctxs)}
        print(f"\nBacktest on the last {args.days:g} days of 1m candles with your config: {g.levels_per_side} levels/side, "
              f"{g.spacing_pct}% apart, ${g.order_usd:.0f}/level, stop {g.stop_beyond_levels:g} level(s) past the edge,\n"
              f"trend filter {r.trend_max_pct}%/{r.trend_window_min}min, cooldown {r.cooldown_min:g} min, "
              f"maker {f.maker_pct}% taker {f.taker_pct}%. Funding and queue position are ignored.\n")
        hdr = f"{'coin':<6}{'price':>11}{'sprd':>7}{'trips':>7}{'stops':>6}{'fees $':>8}{'net $':>9}{'$/day':>8}{'maxDD $':>9}{'on %':>6}"
        print(hdr)
        print("-" * len(hdr))
        for coin in coins:
            if coin not in uni:
                print(f"{coin:<6} not a Hyperliquid perp")
                continue
            a, c = uni[coin]
            try:
                book = await info.l2book(coin)
                bid, ask = float(book["levels"][0][0]["px"]), float(book["levels"][1][0]["px"])
                spread_bps = (ask - bid) / ((ask + bid) / 2) * 1e4
                candles = await info.candles_1m(coin, int(args.days * 1440))
            except Exception as e:  # noqa: BLE001
                print(f"{coin:<6} data error: {e}")
                continue
            res = backtest(candles, coin, int(a["szDecimals"]), g, r, f, cfg.paper.fill_rule == "touch")
            days = max(res.days, 1e-9)
            on = res.hours_running / (days * 24) * 100
            print(f"{coin:<6}{float(c['markPx']):>11.6g}{spread_bps:>6.1f}b{res.trips:>7}{res.stops:>6}{res.fees:>8.2f}"
                  f"{res.net:>+9.2f}{res.net / days:>+8.2f}{res.max_dd:>9.2f}{on:>5.0f}%")
        print("\nRead this as a rough guide: a few choppy days can look great and one trending day can erase them."
              "\nStops are where grids lose money; compare 'stops' with 'trips'.")
    finally:
        await info.close()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="hlgrid", description="Hyperliquid grid / market-making bot")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("-c", "--config", default="config.toml")
    r.add_argument("--headless", action="store_true")
    r.add_argument("--demo", action="store_true")
    t = sub.add_parser("tui")
    t.add_argument("-c", "--config", default="config.toml")
    p = sub.add_parser("probe")
    p.add_argument("coins", nargs="*", help="coins to backtest (default: the configured coin)")
    p.add_argument("-c", "--config", default="config.toml")
    p.add_argument("--days", type=float, default=3.0, help="days of 1m history (max about 3.4)")
    args = ap.parse_args(argv)
    if args.cmd == "probe":
        args.days = max(0.1, min(args.days, 3.4))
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
