"""Scanner engine: one sport per paid API call, paced to the credit budget; finds arbs, logs them to CSV,
sends optional Telegram alerts and serves its state to the dashboard. It never places a bet."""
from __future__ import annotations

import asyncio
import csv
import logging
import random
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

import aiohttp
from aiohttp import web

from . import demo as demo_mod
from .config import AppCfg
from .oddsapi import ApiError, OddsApi, next_reset, pace_interval
from .scanner import find_arbs

log = logging.getLogger("surebet")


class RingHandler(logging.Handler):
    def __init__(self, n=300):
        super().__init__()
        self.lines: deque[str] = deque(maxlen=n)

    def emit(self, record):
        self.lines.append(f"{time.strftime('%H:%M:%S', time.localtime(record.created))} {record.levelname[0]} {record.getMessage()}")


def setup_logging(data_dir: str, to_stderr: bool) -> RingHandler:
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = RotatingFileHandler(Path(data_dir) / "surebet.log", maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if to_stderr:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
    ring = RingHandler()
    root.addHandler(ring)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    return ring


def fmt_arb(o: dict) -> str:
    head = "sure bet" if o["profit"] > 0 else "near miss (NOT a sure bet)"
    lines = [f"{o['pct']:.2f}% {head}: {o['profit']:+.2f} GBP on {o['outlay']:.0f} GBP",
             f"{o['sport']}: {o['event']}  ({o['market']}{' ' + o['line'] if o['line'] else ''})"]
    for lg in o["legs"]:
        if lg["kind"] == "lay":
            lines.append(f"  LAY  {lg['outcome']} @ {lg['odds']} on {lg['book']}: stake £{lg['stake']:.2f} (liability £{lg['liability']:.2f})")
        else:
            lines.append(f"  BACK {lg['outcome']} @ {lg['odds']} on {lg['book']}: £{lg['stake']:.2f}")
    if o["suspicious"]:
        lines.append("  CHECK: edge this big is usually a price error or a stale quote; the bookie may void it.")
    return "\n".join(lines)


class Engine:
    def __init__(self, cfg: AppCfg, ring: RingHandler, demo: bool = False):
        self.cfg = cfg
        self.ring = ring
        self.demo = demo
        self.stop = asyncio.Event()
        self.wake = asyncio.Event()
        self.paused = False
        self.started = time.time()
        self.api: OddsApi | None = None
        self.sports: list[str] = list(demo_mod.DEMO_SPORTS if demo else cfg.api.sports)
        self.inactive: list[str] = []
        self.idx = 0
        self.opps: dict[str, dict] = {}          # id -> opportunity, latest scan of its sport
        self.by_sport: dict[str, dict] = {}      # sport -> {events, lines, books, best_pct, ts, error}
        self.stats = dict(calls=0, errors=0, found=0, alerts=0, last_call=0.0, next_call=0.0, best_today=0.0)
        self.alerted: dict[str, float] = {}
        self.cost = len(cfg.api.markets) * len(cfg.api.regions)
        self._csv = Path(cfg.data_dir) / "arbs.csv"
        self._rng = random.Random(7)

    # --------------------------------------------------------------- scanning
    async def refresh_sports(self) -> None:
        """Free call: drop configured sports that are out of season so no credits go on them."""
        if self.demo:
            return
        try:
            active = {s["key"] for s in await self.api.sports() if s.get("active")}
        except Exception as e:  # noqa: BLE001
            log.warning("sports list failed: %s", e)
            return
        want = self.cfg.api.sports
        self.sports = [s for s in want if s in active] or list(want)
        self.inactive = [s for s in want if s not in active]
        log.info("in season: %d of %d sports%s", len(self.sports), len(want),
                 f" (skipping {', '.join(self.inactive)})" if self.inactive else "")

    async def scan_one(self) -> None:
        sport = self.sports[self.idx % len(self.sports)]
        self.idx += 1
        t0 = time.time()
        try:
            if self.demo:
                events = demo_mod.make_events(sport, self._rng)
            else:
                events = await self.api.odds(sport, self.cfg.api.regions, self.cfg.api.markets)
        except (ApiError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.stats["errors"] += 1
            self.by_sport[sport] = {**self.by_sport.get(sport, {}), "error": str(e), "ts": time.time()}
            log.warning("%s: %s", sport, e)
            return
        self.stats["calls"] += 1
        self.stats["last_call"] = time.time()
        opps, st = find_arbs(events, self.cfg)
        self.by_sport[sport] = {**st, "ts": time.time(), "error": ""}
        old = {k for k, o in self.opps.items() if o["sport_key"] == sport}
        for k in old - {o["id"] for o in opps}:
            gone = self.opps.pop(k)
            log.info("gone after %s: %.2f%% %s", _dur(time.time() - gone["first_seen"]), gone["pct"], gone["event"])
        for o in opps:
            prev = self.opps.get(o["id"])
            o["first_seen"] = prev["first_seen"] if prev else time.time()
            o["last_seen"] = time.time()
            self.opps[o["id"]] = o
            if not prev:
                self.stats["found"] += 1
                self.stats["best_today"] = max(self.stats["best_today"], 0 if o["suspicious"] else o["pct"])
                log.info("ARB %.2f%% +£%.2f %s %s [%s]%s", o["pct"], o["profit"], o["event"], o["market"], o["books"],
                         " (suspicious)" if o["suspicious"] else "")
                self._record(o)
            await self._alert(o)
        rem = "" if self.api is None or self.api.remaining is None else f", {self.api.remaining} credits left"
        log.info("%s: %d events, %d lines, %d books, best %.2f%%, %d arbs (%.1fs%s)", sport, st["events"], st["lines"],
                 st["books"], st["best_pct"], len(opps), time.time() - t0, rem)

    def _record(self, o: dict) -> None:
        new = not self._csv.exists()
        with self._csv.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time", "sport", "event", "start", "market", "line", "kind", "pct", "profit", "outlay", "legs", "suspicious"])
            legs = " | ".join(f"{lg['kind']} {lg['outcome']} @{lg['odds']} {lg['book']} £{lg['stake']:.2f}" for lg in o["legs"])
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), o["sport"], o["event"],
                        time.strftime("%Y-%m-%d %H:%M", time.localtime(o["start"])), o["market"], o["line"], o["kind"],
                        f"{o['pct']:.3f}", f"{o['profit']:.2f}", f"{o['outlay']:.2f}", legs, o["suspicious"]])

    async def _alert(self, o: dict) -> None:
        c = self.cfg
        if self.demo or not (c.alerts.telegram and c.telegram_token and c.telegram_chat):
            return
        if o["pct"] < c.alerts.min_profit_pct or o["suspicious"]:
            return
        last = self.alerted.get(o["id"])
        if last is not None and o["pct"] < last + 0.5:
            return
        self.alerted[o["id"]] = o["pct"]
        try:
            async with aiohttp.ClientSession() as s:
                await s.post(f"https://api.telegram.org/bot{c.telegram_token}/sendMessage",
                             json={"chat_id": c.telegram_chat, "text": fmt_arb(o)}, timeout=aiohttp.ClientTimeout(total=10))
            self.stats["alerts"] += 1
        except Exception as e:  # noqa: BLE001
            log.warning("telegram alert failed: %s", e)

    def interval(self) -> float:
        if self.demo:
            return 4.0
        a = self.cfg.api
        return pace_interval(self.api.remaining if self.api else None, self.cost, time.time(), a.quota_reset_day,
                             a.reserve_credits, a.min_interval_s, a.max_interval_s)

    # --------------------------------------------------------------- loops
    async def _scan_loop(self):
        last_sports = 0.0
        while not self.stop.is_set():
            if time.time() - last_sports > 3600:
                await self.refresh_sports()
                last_sports = time.time()
            if not self.paused:
                await self.scan_one()
            wait = self.interval()
            self.stats["next_call"] = time.time() + wait
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass
            # stale opps (sport not rescanned for a long time) are dropped, prices will have moved
            cutoff = time.time() - max(3 * 3600, 2 * wait * max(1, len(self.sports)))
            for k in [k for k, o in self.opps.items() if o["last_seen"] < cutoff or o["start"] < time.time()]:
                self.opps.pop(k)

    async def _heartbeat(self):
        while not self.stop.is_set():
            await asyncio.sleep(600)
            log.info("heartbeat: %d calls, %d live arbs, %d found since start, credits left %s",
                     self.stats["calls"], len(self.opps), self.stats["found"],
                     "?" if not self.api or self.api.remaining is None else self.api.remaining)

    async def control(self, action: str) -> None:
        if action == "pause":
            self.paused = not self.paused
            log.info("scanning %s", "paused" if self.paused else "resumed")
        elif action == "scan":
            log.info("scan now requested (uses %d credit%s)", self.cost, "" if self.cost == 1 else "s")
            self.wake.set()

    async def _status_server(self) -> web.AppRunner:
        app = web.Application()

        async def state(_req):
            return web.json_response(self.snapshot())

        async def control(req):
            await self.control(req.query.get("action", ""))
            return web.json_response({"ok": True})

        app.router.add_get("/state", state)
        app.router.add_post("/control", control)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.cfg.status_port).start()
        return runner

    async def run(self) -> None:
        log.info("surebet starting (%s): %d sports, regions %s, markets %s, %d credit(s) per call",
                 "DEMO" if self.demo else "live odds", len(self.sports), ",".join(self.cfg.api.regions),
                 ",".join(self.cfg.api.markets), self.cost)
        if not self.demo and not self.cfg.api_key:
            log.error("no ODDS_API_KEY yet. Get a free key at the-odds-api.com, then run: betkey YOUR_KEY")
        runner = None
        try:
            runner = await self._status_server()
        except OSError as e:
            log.warning("status port %d busy (%s); dashboard attach disabled", self.cfg.status_port, e)
        async with aiohttp.ClientSession() as s:
            self.api = OddsApi(s, self.cfg.api_key)
            tasks = [asyncio.create_task(self._scan_loop()), asyncio.create_task(self._heartbeat())]
            await self.stop.wait()
            for t in tasks:
                t.cancel()
        if runner:
            await runner.cleanup()

    def snapshot(self) -> dict:
        now = time.time()
        opps = sorted(self.opps.values(), key=lambda o: (o["suspicious"], -o["pct"]))
        for o in opps:
            o["age"] = int(now - o["first_seen"])
        api = self.api
        return dict(
            demo=self.demo, paused=self.paused, has_key=bool(self.cfg.api_key) or self.demo,
            stake=self.cfg.stake.total, min_pct=self.cfg.filter.min_profit_pct, alert_pct=self.cfg.alerts.min_profit_pct,
            telegram=bool(self.cfg.telegram_token and self.cfg.telegram_chat),
            quota=dict(remaining=None if not api else api.remaining, used=None if not api else api.used,
                       monthly=self.cfg.api.monthly_credits, cost=self.cost, interval=self.interval(),
                       next_call=self.stats["next_call"], reset=next_reset(now, self.cfg.api.quota_reset_day)),
            stats=self.stats, sports=self.sports, inactive=self.inactive,
            by_sport={k: v for k, v in self.by_sport.items()}, my_books=self.cfg.filter.my_books,
            opps=opps[:60], log=list(self.ring.lines)[-60:], started=self.started,
        )


def _dur(s: float) -> str:
    return f"{s:.0f}s" if s < 120 else f"{s / 60:.0f}m"
