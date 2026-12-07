"""CLI.

  surebet run               scanner + dashboard in one process
  surebet run --headless    scanner only, for systemd; attach the dashboard with `surebet tui`
  surebet run --demo        made-up odds, no key or network needed
  surebet tui               attach the dashboard to the running scanner
  surebet probe             check the API key and print arbs for one sport (costs 1 credit per market)
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
import urllib.request

from .config import load_config
from .engine import Engine, fmt_arb, setup_logging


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
            urllib.request.urlopen(req, timeout=10).read()
        await asyncio.to_thread(post)

    return provider, control


async def _run(args) -> None:
    cfg = load_config(args.config)
    if args.demo:
        cfg.data_dir = cfg.data_dir.rstrip("/") + "-demo"
        cfg.status_port += 1
    ring = setup_logging(cfg.data_dir, to_stderr=args.headless)
    eng = Engine(cfg, ring, demo=args.demo)
    if args.headless:
        await eng.run()
        return
    from .tui import BetDesk

    async def provider():
        return eng.snapshot()

    task = asyncio.create_task(eng.run())
    try:
        await BetDesk(provider, eng.control).run_async()
    finally:
        eng.stop.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 5)


async def _tui(args) -> None:
    cfg = load_config(args.config)
    from .tui import BetDesk
    provider, control = _attach_funcs(cfg.status_port)
    await BetDesk(provider, control, attached=True).run_async()


async def _probe(args) -> None:
    import aiohttp

    from .oddsapi import OddsApi
    from .scanner import find_arbs
    cfg = load_config(args.config)
    if args.min is not None:
        cfg.filter.min_profit_pct = args.min
    if not cfg.api_key:
        print("No API key. Get a free one at https://the-odds-api.com (Get API Key, Starter plan), then: betkey YOUR_KEY")
        sys.exit(1)
    async with aiohttp.ClientSession() as s:
        api = OddsApi(s, cfg.api_key)
        try:
            sports = await api.sports()
        except Exception as e:  # noqa: BLE001
            print(f"The Odds API FAILED: {e}")
            sys.exit(1)
        active = {x["key"] for x in sports if x.get("active")}
        print(f"The Odds API OK: {len(active)} sports in season, {api.remaining} credits left this month")
        sport = args.sport or next((x for x in cfg.api.sports if x in active), "soccer_epl")
        events = await api.odds(sport, cfg.api.regions, cfg.api.markets)
        opps, st = find_arbs(events, cfg)
        print(f"{sport}: {st['events']} upcoming events, {st['lines']} lines, {st['books']} bookmakers "
              f"(cost {api.last_cost} credit{'s' if api.last_cost != 1 else ''}, {api.remaining} left)")
        print(f"best combined price: {st['best_pct']:+.2f}% (positive = sure bet)\n")
        if not opps:
            print(f"No sure bets above {cfg.filter.min_profit_pct}% right now. Try: betprobe --min -2 to see near misses.")
        for o in opps[: args.n]:
            print(fmt_arb(o) + "\n")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="surebet", description="Bookmaker sure-bet (arbitrage) scanner. Alerts only, never bets.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("-c", "--config", default="config.toml")
    r.add_argument("--headless", action="store_true")
    r.add_argument("--demo", action="store_true")
    t = sub.add_parser("tui")
    t.add_argument("-c", "--config", default="config.toml")
    p = sub.add_parser("probe")
    p.add_argument("-c", "--config", default="config.toml")
    p.add_argument("--sport", help="sport key, e.g. soccer_epl (default: first in-season sport in config)")
    p.add_argument("--min", type=float, help="show arbs down to this %% (negative shows near misses)")
    p.add_argument("-n", type=int, default=10)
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
