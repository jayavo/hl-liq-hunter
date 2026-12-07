"""Scanner engine: download both catalogs, match, price matched pairs from the live
order books, log opportunities and paper-trade them. No live order code exists here."""
from __future__ import annotations

import asyncio
import csv
import logging
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

import aiohttp
from aiohttp import web

from .arb import Fill, apr_pct, walk
from .config import AppCfg, load_pairs
from .ledger import Ledger, Position
from .matcher import Match, match_markets

log = logging.getLogger("pkarb")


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
    fh = RotatingFileHandler(Path(data_dir) / "pkarb.log", maxBytes=5_000_000, backupCount=3)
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


class Engine:
    def __init__(self, cfg: AppCfg, ring: RingHandler, demo: bool = False):
        self.cfg = cfg
        self.ring = ring
        self.demo = demo
        self.stop = asyncio.Event()
        self.paused = False
        self.started = time.time()
        self.poly: list = []
        self.kalshi: list = []
        self.matches: list[Match] = []
        self.opps: dict[str, dict] = {}         # match id -> latest priced result
        self.stats = dict(catalogs=0, cycles=0, books=0, opps_seen=0, entries=0, last_catalog=0.0, last_cycle=0.0)
        self.ledger = Ledger.load(Path(cfg.data_dir) / "ledger.json", cfg.paper.bankroll_usd)
        self.feeds = None
        self._csv = Path(cfg.data_dir) / "opportunities.csv"

    # ------------------------------------------------------------------ catalogs
    async def refresh_catalog(self) -> None:
        t0 = time.time()
        k, p = await asyncio.gather(self.feeds.kalshi_markets(), self.feeds.poly_markets(), return_exceptions=True)
        for name, v in (("kalshi", k), ("polymarket", p)):
            if isinstance(v, Exception):
                log.warning("%s catalog failed: %s", name, v)
        if not isinstance(k, Exception):
            self.kalshi = k
        if not isinstance(p, Exception):
            self.poly = p
        try:
            confirmed, blocked = load_pairs(self.cfg)
        except Exception as e:  # noqa: BLE001
            log.warning("pairs file unreadable: %s", e)
            confirmed, blocked = [], set()
        m = self.cfg.match
        self.matches = await asyncio.to_thread(match_markets, self.poly, self.kalshi, m.min_score,
                                               m.max_close_gap_days, confirmed, blocked)
        ids = {x.id for x in self.matches}
        self.opps = {i: o for i, o in self.opps.items() if i in ids}
        self.stats["catalogs"] += 1
        self.stats["last_catalog"] = time.time()
        log.info("catalog: kalshi %d, polymarket %d binary markets, %d matched (%d confirmed) in %.1fs",
                 len(self.kalshi), len(self.poly), len(self.matches),
                 sum(x.confirmed for x in self.matches), time.time() - t0)

    # ------------------------------------------------------------------ pricing
    @staticmethod
    def screen(mt: Match) -> float:
        """Cheapest YES+NO combination from listing quotes (no fees). 9 = unknown."""
        p, k = mt.poly, mt.kalshi
        k_yes, k_no = (k.no_ask, k.yes_ask) if mt.invert else (k.yes_ask, k.no_ask)
        best = 9.0
        if p.yes_ask and k_no:
            best = min(best, p.yes_ask + k_no)
        if p.no_ask and k_yes:
            best = min(best, p.no_ask + k_yes)
        return best

    async def price(self, mt: Match) -> dict:
        (p_yes, p_no), (k_yes, k_no) = await asyncio.gather(
            self.feeds.poly_book(mt.poly.yes_token), self.feeds.kalshi_book(mt.kalshi.key))
        self.stats["books"] += 2
        if mt.invert:
            k_yes, k_no = k_no, k_yes
        f, pc = self.cfg.fees, self.cfg.paper
        budget = pc.bankroll_usd * pc.max_per_arb_pct / 100
        best: Fill | None = None
        for d, pa, ka in (("PY_KN", p_yes, k_no), ("PN_KY", p_no, k_yes)):
            fill = walk(d, pa, ka, budget, f.kalshi_taker_rate, f.poly_taker_rate, 0.0, f.gas_and_transfer_usd)
            if fill.contracts and (best is None or fill.profit > best.profit):
                best = fill
        top = min((pa[0][0] + ka[0][0] for pa, ka in ((p_yes, k_no), (p_no, k_yes)) if pa and ka), default=0)
        days = max((max(mt.poly.close_ts, mt.kalshi.close_ts) - time.time()) / 86400, 0.0)
        out = dict(id=mt.id, poly=mt.poly.text, kalshi=mt.kalshi.text, score=mt.score, confirmed=mt.confirmed,
                   top_gross=round(top, 4), days=round(days, 1), ts=time.time(),
                   poly_url=mt.poly.url, kalshi_url=mt.kalshi.url, contracts=0, edge_pct=0.0, apr_pct=0.0, profit=0.0)
        if best and best.profit > 0:
            out.update(direction=best.direction, contracts=best.contracts, cost=round(best.cost, 2),
                       fees=round(best.poly_fee + best.kalshi_fee, 2), profit=round(best.profit, 2),
                       edge_pct=round(best.edge_pct, 2), apr_pct=round(apr_pct(best.edge_pct, days), 1),
                       poly_px=round(best.poly_vwap, 3), kalshi_px=round(best.kalshi_vwap, 3))
        return out

    def _maybe_enter(self, mt: Match, o: dict) -> None:
        pc = self.cfg.paper
        if o["contracts"] < pc.min_contracts or o["edge_pct"] < pc.min_edge_pct or o["apr_pct"] < pc.min_apr_pct:
            return
        if not mt.confirmed and not self.cfg.match.auto_trade_unconfirmed:
            return
        if self.paused or self.ledger.holds(mt.id) or o["cost"] > self.ledger.cash:
            return
        pos = Position(id=f"{int(time.time())}-{len(self.ledger.closed) + len(self.ledger.open)}", match_id=mt.id,
                       poly_text=mt.poly.text, kalshi_text=mt.kalshi.text, direction=o["direction"],
                       contracts=o["contracts"], cost=o["cost"], fees=o["fees"], edge_pct=o["edge_pct"],
                       apr_pct=o["apr_pct"], opened=time.time(),
                       settle_ts=max(mt.poly.close_ts, mt.kalshi.close_ts) + 86400, confirmed=mt.confirmed,
                       poly_url=mt.poly.url, kalshi_url=mt.kalshi.url)
        self.ledger.add(pos)
        self.stats["entries"] += 1
        log.info("PAPER ARB %s x%d cost $%.2f -> +$%.2f (%.2f%%, %.0f%% APR) %s | %s",
                 o["direction"], o["contracts"], o["cost"], o["profit"], o["edge_pct"], o["apr_pct"],
                 mt.poly.text[:50], "confirmed" if mt.confirmed else f"auto {mt.score:.2f}")

    def _record(self, o: dict) -> None:
        new = not self._csv.exists()
        with self._csv.open("a", newline="") as fh:
            w = csv.writer(fh)
            if new:
                w.writerow(["time", "confirmed", "score", "direction", "contracts", "cost", "fees", "profit",
                            "edge_pct", "apr_pct", "days", "poly", "kalshi"])
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), o["confirmed"], o["score"], o.get("direction"),
                        o["contracts"], o.get("cost"), o.get("fees"), o["profit"], o["edge_pct"], o["apr_pct"],
                        o["days"], o["poly"], o["kalshi"]])

    async def cycle(self) -> None:
        for p in self.ledger.settle_due():
            log.info("SETTLED %s x%d: +$%.2f (paper assumes both venues settled the same way)",
                     p.direction, p.contracts, p.profit)
        sc = self.cfg.scan
        ranked = sorted(((self.screen(m), m) for m in self.matches if m.poly.yes_token), key=lambda x: x[0])
        # confirmed pairs always get priced; others only when listing prices look close
        todo = [m for g, m in ranked if m.confirmed or g < sc.screen_gross_max][: sc.max_books_per_cycle]
        results = await asyncio.gather(*(self.price(m) for m in todo), return_exceptions=True)
        for m, r in zip(todo, results):
            if isinstance(r, Exception):
                continue
            prev = self.opps.get(m.id)
            self.opps[m.id] = r
            if r["profit"] > 0 and r["edge_pct"] >= self.cfg.paper.min_edge_pct:
                if not prev or prev.get("edge_pct", 0) < self.cfg.paper.min_edge_pct:
                    self.stats["opps_seen"] += 1
                    self._record(r)
                self._maybe_enter(m, r)
        self.stats["cycles"] += 1
        self.stats["last_cycle"] = time.time()

    # ------------------------------------------------------------------ loops
    async def _catalog_loop(self):
        while not self.stop.is_set():
            try:
                await self.refresh_catalog()
            except Exception as e:  # noqa: BLE001
                log.warning("catalog refresh error: %s", e)
            await self._sleep(self.cfg.scan.catalog_every_s)

    async def _cycle_loop(self):
        while not self.stop.is_set():
            if self.matches:
                try:
                    await self.cycle()
                except Exception as e:  # noqa: BLE001
                    log.warning("scan cycle error: %s", e)
            await self._sleep(self.cfg.scan.quote_every_s if self.matches else 3)

    async def _heartbeat(self):
        while not self.stop.is_set():
            await self._sleep(120)
            live = sum(1 for o in self.opps.values() if o["edge_pct"] >= self.cfg.paper.min_edge_pct)
            log.info("heartbeat: %d pairs, %d live arbs >= %.1f%%, paper cash $%.2f locked $%.2f realised %+.2f",
                     len(self.matches), live, self.cfg.paper.min_edge_pct, self.ledger.cash,
                     self.ledger.locked, self.ledger.realised)

    async def _sleep(self, s: float):
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=s)
        except asyncio.TimeoutError:
            pass

    async def control(self, action: str) -> None:
        if action == "pause":
            self.paused = not self.paused
            log.info("paper entries %s", "PAUSED" if self.paused else "RESUMED")
        elif action == "rescan":
            await self.refresh_catalog()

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
        log.info("pk-arb starting in PAPER mode (bankroll $%.2f)%s", self.cfg.paper.bankroll_usd,
                 " [DEMO data]" if self.demo else "")
        runner = None
        try:
            runner = await self._status_server()
        except OSError as e:
            log.warning("status port %d busy (%s); dashboard attach disabled", self.cfg.status_port, e)
        async with aiohttp.ClientSession() as session:
            if self.demo:
                from .demo import FakeFeeds
                self.feeds = FakeFeeds()
            else:
                from .feeds import Feeds
                self.feeds = Feeds(session, self.cfg.scan.max_days_to_close)
            tasks = [asyncio.create_task(c()) for c in (self._catalog_loop, self._cycle_loop, self._heartbeat)]
            await self.stop.wait()
            for t in tasks:
                t.cancel()
        if runner:
            await runner.cleanup()

    # ------------------------------------------------------------------ snapshot for the dashboard
    def snapshot(self) -> dict:
        L, pc = self.ledger, self.cfg.paper
        opps = sorted(self.opps.values(), key=lambda o: (-(o["edge_pct"] if o["profit"] > 0 else -9), o["top_gross"] or 9))
        return dict(
            now=time.time(), started=self.started, paused=self.paused, demo=self.demo,
            counts=dict(kalshi=len(self.kalshi), poly=len(self.poly), matches=len(self.matches),
                        confirmed=sum(m.confirmed for m in self.matches)),
            stats=self.stats, min_edge=pc.min_edge_pct, min_apr=pc.min_apr_pct,
            feed_errors=getattr(self.feeds, "errors", 0), last_error=getattr(self.feeds, "last_error", ""),
            wallet=dict(bankroll=L.bankroll, cash=round(L.cash, 2), locked=round(L.locked, 2),
                        expected=round(L.expected, 2), realised=round(L.realised, 2),
                        open=len(L.open), closed=len(L.closed)),
            opps=opps[:40],
            matches=[dict(poly=m.poly.text, kalshi=m.kalshi.text, score=m.score, confirmed=m.confirmed,
                          gross=round(self.screen(m), 3)) for m in sorted(self.matches, key=lambda m: -m.score)[:60]],
            positions=[dict(direction=p.direction, contracts=p.contracts, cost=p.cost, profit=round(p.profit, 2),
                            edge_pct=p.edge_pct, apr_pct=p.apr_pct, settle_ts=p.settle_ts, confirmed=p.confirmed,
                            poly=p.poly_text) for p in L.open],
            log=list(self.ring.lines)[-60:],
        )
