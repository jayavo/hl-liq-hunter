"""CLI.

  bfbot run               engine + dashboard in one process
  bfbot run --headless    engine only, for systemd; attach the dashboard with `bfbot tui`
  bfbot run --demo        made-up races, no account or network needed
  bfbot tui               attach the dashboard to the running engine
  bfbot probe             check the Betfair login and show the next races (places no bets)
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
            urllib.request.urlopen(req, timeout=10).read()
        await asyncio.to_thread(post)

    return provider, control


async def _run(args) -> None:
    cfg = load_config(args.config)
    if args.demo:
        cfg.data_dir = cfg.data_dir.rstrip("/") + "-demo"
        cfg.status_port += 1
        cfg.mode = "paper"
    ring = setup_logging(cfg.data_dir, to_stderr=args.headless)
    eng = Engine(cfg, ring, demo=args.demo)
    if args.headless:
        await eng.run()
        return
    from .tui import BfDesk

    async def provider():
        return eng.snapshot()

    task = asyncio.create_task(eng.run())
    try:
        await BfDesk(provider, eng.control).run_async()
    finally:
        eng.stop.set()
        eng.wake.set()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(task, 5)


async def _tui(args) -> None:
    cfg = load_config(args.config)
    from .tui import BfDesk
    provider, control = _attach_funcs(cfg.status_port)
    await BfDesk(provider, control, attached=True).run_async()


async def _probe(args) -> None:
    import aiohttp

    from .bfapi import BetfairError, BfApi
    from .market import apply_book, from_catalogue
    cfg = load_config(args.config)
    if not cfg.has_login:
        print("No Betfair login saved yet. Run: bflogin")
        sys.exit(1)
    print(f"mode: {'LIVE (real money)' if cfg.live else 'PAPER (no real bets)'}"
          + ("  [config says live, but LIVE_TRADING=I_UNDERSTAND is missing from .env]" if cfg.mode == "live" and not cfg.live_ok else ""))
    async with aiohttp.ClientSession() as s:
        api = BfApi(s, cfg.app_key, cfg.username, cfg.password, cfg.cert_file, cfg.key_file)
        try:
            await api.login()
        except BetfairError as e:
            print(f"Betfair login FAILED ({api.login_kind} login): {e}")
            sys.exit(1)
        except Exception as e:  # noqa: BLE001
            print(f"could not reach Betfair: {e}")
            sys.exit(1)
        print(f"Betfair login OK ({api.login_kind} login)")
        try:
            f = await api.get_account_funds()
            print(f"balance £{f.get('availableToBetBalance', 0):.2f} available, exposure £{f.get('exposure', 0):.2f}")
        except BetfairError as e:
            print(f"could not read balance: {e}")
        mc = cfg.markets
        try:
            cat = await api.list_market_catalogue(mc.event_type_id, mc.countries, mc.market_types, hours=6, max_results=10)
        except BetfairError as e:
            print(f"market list FAILED: {e}  (INVALID_APP_KEY means the app key is wrong; run bflogin)")
            sys.exit(1)
        if not cat:
            print(f"no {'/'.join(mc.countries)} {'/'.join(mc.market_types)} markets in the next 6 hours "
                  "(racing usually runs from about 12:00 to 21:00 UK time)")
            return
        print(f"\nnext {len(cat)} races:")
        for c in cat:
            print(f"  {time.strftime('%a %H:%M', time.localtime(apply_ts(c)))}  {c.get('event', {}).get('venue', '')}"
                  f"  {len(c.get('runners', []))} runners  {c['marketId']}")
        m = from_catalogue(cat[0])
        books = await api.list_market_book([m.id])
        if books:
            apply_book(m, books[0])
            print(f"\n{m.name}: status {m.status}, prices {'DELAYED (delayed/test key)' if m.delayed else 'LIVE'}, "
                  f"matched {'hidden' if m.total_matched is None else f'£{m.total_matched:,.0f}'}")
            for r in sorted(m.active_runners(), key=lambda x: x.best_back or 999)[:6]:
                print(f"  {r.name[:22]:22s} back {r.best_back or '-':>6}  lay {r.best_lay or '-':>6}")
            if m.delayed:
                print("\nDelayed key: fine for paper mode, but prices lag 1-180 s, so paper results will be off and "
                      "live trading is refused until you activate the live key.")
        print("\nAll good. The bot places no real bets unless mode = \"live\" AND LIVE_TRADING=I_UNDERSTAND.")


def apply_ts(c: dict) -> float:
    from .bfapi import to_ts
    return to_ts(c.get("marketStartTime"))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="bfbot", description="Betfair Exchange pre-off horse racing scalper. Paper mode by default.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("-c", "--config", default="config.toml")
    r.add_argument("--headless", action="store_true")
    r.add_argument("--demo", action="store_true")
    t = sub.add_parser("tui")
    t.add_argument("-c", "--config", default="config.toml")
    p = sub.add_parser("probe")
    p.add_argument("-c", "--config", default="config.toml")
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
