"""CLI.

  pkarb run               engine + dashboard in one process (paper only)
  pkarb run --headless    engine only, for systemd; attach the dashboard with `pkarb tui`
  pkarb run --demo        synthetic markets, no network
  pkarb tui               attach the dashboard to a running headless engine
  pkarb probe             one-off check: can this machine reach both APIs? prints top matches
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import time
import urllib.request

from .config import load_config, load_pairs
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
        cfg.scan.quote_every_s = 3
        cfg.status_port += 1
    ring = setup_logging(cfg.data_dir, to_stderr=args.headless)
    eng = Engine(cfg, ring, demo=args.demo)
    if args.headless:
        await eng.run()
        return
    from .tui import ArbDesk

    async def provider():
        return eng.snapshot()

    task = asyncio.create_task(eng.run())
    try:
        await ArbDesk(provider, eng.control).run_async()
    finally:
        eng.stop.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 5)


async def _tui(args) -> None:
    cfg = load_config(args.config)
    from .tui import ArbDesk
    provider, control = _attach_funcs(cfg.status_port)
    await ArbDesk(provider, control, attached=True).run_async()


async def _probe(args) -> None:
    import aiohttp

    from .arb import apr_pct
    from .feeds import Feeds
    from .matcher import match_markets
    cfg = load_config(args.config)
    async with aiohttp.ClientSession() as s:
        f = Feeds(s, cfg.scan.max_days_to_close)
        t = time.time()
        try:
            k = await f.kalshi_markets()
            print(f"Kalshi     OK  {len(k)} open markets ({time.time() - t:.0f}s)")
        except Exception as e:  # noqa: BLE001
            print(f"Kalshi     FAILED {e}")
            k = []
        t = time.time()
        try:
            p = await f.poly_markets()
            print(f"Polymarket OK  {len(p)} binary markets of {f.poly_raw} open ({time.time() - t:.0f}s)")
        except Exception as e:  # noqa: BLE001
            print(f"Polymarket FAILED {e}")
            p = []
        confirmed, blocked = load_pairs(cfg)
        ms = match_markets(p, k, cfg.match.min_score, cfg.match.max_close_gap_days, confirmed, blocked)
        print(f"Matched    {len(ms)} pairs\n")
        eng = Engine(cfg, setup_logging(cfg.data_dir, False))
        eng.feeds = f
        ms.sort(key=Engine.screen)
        for m in ms[: args.n]:
            try:
                o = await eng.price(m)
            except Exception as e:  # noqa: BLE001
                print(f"  book error {m.kalshi.key}: {e}")
                continue
            tag = f"ARB {o['edge_pct']:.2f}% x{o['contracts']} ({apr_pct(o['edge_pct'], o['days']):.0f}% APR)" \
                if o["profit"] > 0 else f"no arb (best YES+NO {o['top_gross']:.3f})"
            print(f"[{m.score:.2f}] {tag}\n   P: {m.poly.text[:90]}\n   K: {m.kalshi.text[:90]}  ({m.kalshi.key})")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="pkarb", description="Polymarket vs Kalshi arbitrage scanner (paper only)")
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
