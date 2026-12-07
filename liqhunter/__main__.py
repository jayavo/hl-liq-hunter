"""CLI.

  liqhunter run                 engine + dashboard in one process (paper mode unless configured live)
  liqhunter run --headless      engine only, for systemd/Docker; dashboard attaches separately
  liqhunter run --demo          synthetic market, no network, to see the desk work
  liqhunter tui                 attach the dashboard to a running headless engine
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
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
            urllib.request.urlopen(req, timeout=5).read()
        await asyncio.to_thread(post)

    return provider, control


async def _run(args) -> None:
    cfg = load_config(args.config)
    if args.demo:
        cfg.execution.mode = "paper"
    ring = setup_logging(cfg.data_dir, to_stderr=args.headless)
    eng = Engine(cfg, ring, demo=args.demo)
    if args.headless:
        await eng.run()
        return
    from .tui import Desk

    async def provider():
        return eng.snapshot()

    task = asyncio.create_task(eng.run())
    app = Desk(provider, eng.control, title="LIQUIDATION DESK · HYPERLIQUID")
    try:
        await app.run_async()
    finally:
        eng.stop.set()
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


async def _tui(args) -> None:
    cfg = load_config(args.config)
    from .tui import Desk
    provider, control = _attach_funcs(cfg.status_port)
    await Desk(provider, control, title="LIQUIDATION DESK · HYPERLIQUID (attached)").run_async()


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="liqhunter", description="Hyperliquid liquidation-cascade hunter")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the engine")
    r.add_argument("-c", "--config", default="config.toml")
    r.add_argument("--headless", action="store_true", help="no dashboard (systemd/Docker)")
    r.add_argument("--demo", action="store_true", help="synthetic market, paper trading, no network")
    t = sub.add_parser("tui", help="attach the dashboard to a running engine")
    t.add_argument("-c", "--config", default="config.toml")
    args = ap.parse_args(argv)
    try:
        asyncio.run(_run(args) if args.cmd == "run" else _tui(args))
    except KeyboardInterrupt:
        pass
    except ValueError as e:
        print(f"config error: {e}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
