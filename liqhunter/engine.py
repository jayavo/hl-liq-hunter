"""The engine: wires the feed, tracker, strategy, risk and executor together and runs 24/7."""
from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import time
from collections import deque
from pathlib import Path

from aiohttp import web

from . import liqmath as lm
from .config import AppCfg
from .executor import BotPosition, ExecError, LiveExecutor, PaperExecutor
from .hlapi import InfoClient, WsFeed
from .ledger import Ledger, day_start
from .market import Candle, Markets
from .strategy import Strategy, Trace, fmt_px
from .tracker import Tracker, refresh_loop

log = logging.getLogger("liqhunter")


class RingHandler(logging.Handler):
    def __init__(self, n=300):
        super().__init__()
        self.buf: deque[str] = deque(maxlen=n)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname).1s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        self.buf.append(self.format(record))


def setup_logging(data_dir: str, to_stderr: bool) -> RingHandler:
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    ring = RingHandler()
    root.addHandler(ring)
    fh = logging.handlers.RotatingFileHandler(Path(data_dir) / "liqhunter.log", maxBytes=20_000_000, backupCount=5)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    root.addHandler(fh)
    if to_stderr:
        sh = logging.StreamHandler()
        sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        root.addHandler(sh)
    for noisy in ("websockets", "aiohttp.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return ring


class Engine:
    def __init__(self, cfg: AppCfg, ring: RingHandler, demo: bool = False):
        self.cfg = cfg
        self.ring = ring
        self.demo = demo
        self.started = time.time()
        self.markets = Markets()
        for c in cfg.scanner.coins:
            self.markets.get_or_add(c)
        sc = cfg.scanner
        self.tracker = Tracker(sc.coins, sc.min_position_usd, sc.max_tracked_addresses,
                               sc.near_pct, sc.refresh_near_sec, sc.refresh_far_sec)
        self.strategy = Strategy(cfg.strategy, cfg.risk.coin_cooldown_sec)
        self.mode = "paper" if (demo or not cfg.live) else "live"
        ledger_name = "demo.db" if demo else "trades.db"
        self.ledger = Ledger(Path(cfg.data_dir) / ledger_name)
        ex = cfg.execution
        if self.mode == "live":
            self.executor = LiveExecutor(cfg.network.resolved_api(), cfg.secret_key, cfg.account_address,
                                         ex.slippage_pct, ex.taker_fee_pct)
        else:
            self.executor = PaperExecutor(ex.slippage_pct, ex.taker_fee_pct)
        self.info = InfoClient(cfg.network.resolved_api(), cfg.network.weight_budget_per_min)
        self.feed: WsFeed | None = None
        self.positions: dict[str, BotPosition] = {}
        self.paused = False
        self.halted = ""
        self.live_equity: float | None = None
        self.equity_start_day = day_start()
        self.equity_start: float | None = None
        self.equity_curve: deque = deque(maxlen=1440)
        self.stop = asyncio.Event()
        self._busy: set[str] = set()
        self.scalper = None
        if cfg.scalper.enabled:
            from .scalper import Scalper
            self.scalper = Scalper(cfg.scalper, self.markets, self.ledger)

    # ------------------------------------------------------------------ equity
    def realized_all(self) -> float:
        return self.ledger.stats(self.mode)["pnl_all"]

    def upnl(self) -> float:
        return sum(p.upnl(self.markets[p.coin].px) for p in self.positions.values())

    def equity(self) -> float:
        if self.mode == "live" and self.live_equity is not None:
            return self.live_equity
        return self.cfg.execution.paper_balance_usd + self.realized_all() + self.upnl()

    def _roll_day(self) -> None:
        ds = day_start()
        if ds != self.equity_start_day or self.equity_start is None:
            self.equity_start_day = ds
            if self.mode == "paper":
                self.equity_start = self.cfg.execution.paper_balance_usd + self.ledger.realized_before("paper", ds)
            else:
                self.equity_start = self.equity()
            self.equity_curve.clear()
            if self.halted.startswith("daily loss"):
                self.halted = ""
                log.info("new UTC day: daily loss halt cleared")

    # ------------------------------------------------------------------ feed
    def on_ws(self, channel: str, data) -> None:
        if channel == "trades":
            for t in data:
                for u in t.get("users", []) or []:
                    self.tracker.add_address(u)
                if self.scalper:
                    try:
                        self.scalper.on_trade(t["coin"], t.get("side") == "B", float(t["px"]), float(t["sz"]))
                    except (KeyError, ValueError):
                        pass
        elif channel == "l2Book":
            m = self.markets.get(data.get("coin"))
            if m:
                lv = data.get("levels", [[], []])
                bids = [(float(x["px"]), float(x["sz"])) for x in lv[0]]
                asks = [(float(x["px"]), float(x["sz"])) for x in lv[1]]
                m.set_book(bids, asks, self.cfg.strategy.depth_range_pct)
        elif channel == "candle":
            m = self.markets.get(data.get("s"))
            if m:
                m.on_candle(Candle(int(data["t"]), float(data["o"]), float(data["h"]), float(data["l"]),
                                   float(data["c"]), float(data["v"])))
        elif channel == "activeAssetCtx":
            coin = data.get("coin")
            m = self.markets.get(coin)
            if m and data.get("ctx", {}).get("markPx"):
                self.on_mark(coin, float(data["ctx"]["markPx"]))

    def on_mark(self, coin: str, px: float, now: float | None = None) -> None:
        m = self.markets[coin]
        m.set_mark(px, now)
        for ev in self.tracker.on_mark(coin, px, now):
            self.strategy.on_liq(ev)
            log.info("LIQ %s %s $%s @ %s (%s..)", coin, ev.side, f"{ev.usd:,.0f}", fmt_px(ev.px), ev.addr[:8])

    async def bootstrap(self) -> None:
        meta, ctxs = await self.info.meta_and_ctxs()
        for i, a in enumerate(meta["universe"]):
            m = self.markets.get(a["name"])
            if m:
                m.sz_decimals = int(a["szDecimals"])
                m.max_leverage = int(a.get("maxLeverage", 20))
                m.set_mark(float(ctxs[i].get("markPx") or 0))
        missing = [c for c in self.cfg.scanner.coins if self.markets[c].mark == 0]
        if missing:
            log.warning("coins not found on Hyperliquid perps, ignoring: %s", missing)
        now_ms = int(time.time() * 1000)
        for c in self.cfg.scanner.coins:
            try:
                for k in await self.info.candles(c, "1m", now_ms - 3 * 3600_000, now_ms):
                    self.markets[c].on_candle(Candle(int(k["t"]), float(k["o"]), float(k["h"]),
                                                     float(k["l"]), float(k["c"]), float(k["v"])))
            except Exception as e:  # noqa: BLE001
                log.warning("candles for %s: %s", c, e)
        log.info("bootstrapped %d coins", len(self.cfg.scanner.coins))

    async def seed_leaderboard(self) -> None:
        sc = self.cfg.scanner
        if not sc.seed_from_leaderboard:
            return
        try:
            data = await self.info.get_json(sc.leaderboard_url)
            rows = data.get("leaderboardRows", [])
            rows.sort(key=lambda r: float(r.get("accountValue") or 0), reverse=True)
            for i, r in enumerate(rows[: sc.leaderboard_top_n]):
                self.tracker.add_address(r["ethAddress"], due=time.time() + i * 0.05)
            log.info("seeded %d addresses from the leaderboard", min(len(rows), sc.leaderboard_top_n))
        except Exception as e:  # noqa: BLE001
            log.warning("leaderboard seed failed (%s); relying on the trades stream", e)

    # ------------------------------------------------------------------ main loop
    async def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        self._roll_day()
        await self._check_kill_switch()
        eq = self.equity()
        # daily loss limit
        if not self.halted and self.equity_start is not None and eq - self.equity_start <= -self.cfg.risk.max_daily_loss_usd:
            self.halted = f"daily loss limit hit ({eq - self.equity_start:+.2f})"
            log.error("HALT: %s; flattening", self.halted)
            await self.flatten("daily loss")
        for coin, m in self.markets.items():
            if m.px <= 0:
                continue
            sigs = self.strategy.tick(coin, m.px, m.depth_usd, self.tracker.liqs(coin), eq, now)
            for s in sigs:
                await self._enter(s)
        await self._manage(now)
        if not self.equity_curve or now - self.equity_curve[-1][0] >= 60:
            self.equity_curve.append((now, round(eq, 2)))

    async def _enter(self, s) -> None:
        r, sc = self.cfg.risk, self.cfg.strategy
        tr: Trace = s.trace
        m = self.markets[s.coin]
        side = "LONG" if s.is_buy else "SHORT"
        usd = lm.position_size(self.equity(), sc.risk_pct, s.tier)
        if sc.size_is_margin:
            usd *= r.leverage
        usd = min(usd, r.max_notional_per_trade_usd)
        why = None
        if self.paused:
            why = "paused"
        elif self.halted:
            why = "halted: " + self.halted
        elif s.coin in self.positions or s.coin in self._busy:
            why = "already in position"
        elif len(self.positions) >= r.max_open_positions:
            why = f"max {r.max_open_positions} open positions"
        elif usd < r.min_notional_usd:
            why = f"size ${usd:.2f} under ${r.min_notional_usd:g} minimum"
        elif usd / r.leverage > self.equity():
            why = "not enough equity for margin"
        if why:
            tr.order = f"no order: {why}"
            log.info("FADE signal %s %s blocked: %s", s.coin, side, why)
            return
        lev = min(r.leverage, m.max_leverage)
        mark = m.px
        tp = mark * (1 + sc.take_profit_pct / 100) if s.is_buy else mark * (1 - sc.take_profit_pct / 100)
        sl = mark * (1 - sc.stop_loss_pct / 100) if s.is_buy else mark * (1 + sc.stop_loss_pct / 100)
        self._busy.add(s.coin)
        try:
            pos = await self.executor.open(s.coin, s.is_buy, usd, mark, m.sz_decimals, lev, tp, sl)
            pos.trace = tr
            self.positions[s.coin] = pos
            tr.order = (f"{self.mode} {side} {pos.size:g} {s.coin} @ {fmt_px(pos.entry)} "
                        f"(${pos.size * pos.entry:,.2f}, {lev}x) tp {fmt_px(tp)} sl {fmt_px(sl)}")
            log.info("ENTER %s", tr.order)
        except (ExecError, Exception) as e:  # noqa: BLE001
            tr.order = f"order failed: {e}"
            log.error("entry %s failed: %s", s.coin, e)
        finally:
            self._busy.discard(s.coin)

    async def _manage(self, now: float) -> None:
        for coin, p in list(self.positions.items()):
            px = self.markets[coin].px
            reason = None
            if (p.is_long and px >= p.tp) or (not p.is_long and px <= p.tp):
                reason = "tp"
            elif (p.is_long and px <= p.sl) or (not p.is_long and px >= p.sl):
                reason = "sl"
            elif now - p.opened >= self.cfg.strategy.max_hold_sec:
                reason = "time"
            if reason:
                await self._close(coin, reason)

    async def _close(self, coin: str, reason: str) -> None:
        p = self.positions.get(coin)
        if not p:
            return
        try:
            px, fee = await self.executor.close(p, self.markets[coin].px)
        except Exception as e:  # noqa: BLE001
            log.error("close %s failed: %s (will retry)", coin, e)
            return
        del self.positions[coin]
        pnl = p.upnl(px) - p.fee_usd - fee
        tr = p.trace
        if tr:
            tr.close = f"{reason} @ {fmt_px(px)} pnl {pnl:+.2f}"
        self.ledger.record(self.mode, coin, "long" if p.is_long else "short", p.size, p.entry, px, p.opened,
                           time.time(), pnl, p.fee_usd + fee, reason, tr.map if tr else "")
        log.info("EXIT %s %s @ %s %s pnl %+.2f", coin, reason, fmt_px(px), "long" if p.is_long else "short", pnl)

    async def flatten(self, reason: str = "manual") -> None:
        if self.scalper:
            self.scalper.flatten()
        for coin in list(self.positions):
            await self._close(coin, reason)

    async def _check_kill_switch(self) -> None:
        f = self.cfg.risk.kill_switch_file
        if f and os.path.exists(f) and self.halted != "kill switch":
            self.halted = "kill switch"
            log.error("KILL switch file %s found: flattening and halting", f)
            await self.flatten("kill")

    async def _tick_loop(self) -> None:
        while not self.stop.is_set():
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("tick failed")
            await asyncio.sleep(1)

    async def _scalp_loop(self) -> None:
        while not self.stop.is_set():
            try:
                if not self.paused:
                    self.scalper.tick()
            except Exception:  # noqa: BLE001
                log.exception("scalper tick failed")
            await asyncio.sleep(0.25)

    async def _heat_loop(self) -> None:
        sc = self.cfg.strategy
        while not self.stop.is_set():
            now = time.time()
            for coin, m in self.markets.items():
                if m.px > 0:
                    m.heat.append((now, m.px, lm.bucketize(self.tracker.liqs(coin), m.px, sc.max_distance_pct, 24)))
            await asyncio.sleep(5 if self.demo else 30)

    async def _live_sync_loop(self) -> None:
        while not self.stop.is_set():
            try:
                self.live_equity = await self.executor.account_value()
                ex_pos = await self.executor.positions() or {}
                for coin in list(self.positions):
                    if abs(ex_pos.get(coin, 0.0)) == 0:   # closed on exchange by TP/SL trigger
                        p = self.positions.pop(coin)
                        px = self.markets[coin].px
                        reason = "tp" if ((px >= p.tp) == p.is_long) else "sl"
                        pnl = p.upnl(px) - 2 * p.fee_usd
                        if p.trace:
                            p.trace.close = f"{reason} (exchange trigger) ~{fmt_px(px)} pnl ~{pnl:+.2f}"
                        self.ledger.record("live", coin, "long" if p.is_long else "short", p.size, p.entry, px,
                                           p.opened, time.time(), pnl, 2 * p.fee_usd, reason + "-trigger")
                        log.info("position %s closed by exchange trigger (%s)", coin, reason)
            except Exception as e:  # noqa: BLE001
                log.warning("live sync: %s", e)
            await asyncio.sleep(10)

    # ------------------------------------------------------------------ status API
    async def _status_server(self) -> web.AppRunner:
        app = web.Application()

        async def state(_req):
            return web.json_response(self.snapshot())

        async def control(req):
            action = req.query.get("action", "")
            if action == "pause":
                self.paused = True
            elif action == "resume":
                self.paused = False
                if self.halted == "kill switch" and not os.path.exists(self.cfg.risk.kill_switch_file):
                    self.halted = ""
            elif action == "flatten":
                await self.flatten("manual")
            else:
                return web.json_response({"error": "unknown action"}, status=400)
            log.info("control: %s", action)
            return web.json_response({"ok": True})

        app.router.add_get("/state", state)
        app.router.add_post("/control", control)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.cfg.status_port).start()   # localhost only
        return runner

    async def control(self, action: str) -> None:
        if action == "pause":
            self.paused = True
        elif action == "resume":
            self.paused = False
        elif action == "flatten":
            await self.flatten("manual")
        log.info("control: %s", action)

    async def _heartbeat_loop(self) -> None:
        """Log one line every 2 minutes so the LOG panel and journal show the engine is alive."""
        while not self.stop.is_set():
            try:
                await asyncio.wait_for(self.stop.wait(), timeout=120)
                return
            except asyncio.TimeoutError:
                pass
            n_pos = sum(len(v) for v in self.tracker.by_coin.values())
            bands = sum(1 for c in self.snapshot()["coins"] if c.get("long") or c.get("short"))
            log.info("alive: %d wallets checked, %d open positions tracked, %d coins with clusters, %d refreshes",
                     len(self.tracker.addrs), n_pos, bands, self.tracker.refreshes)

    # ------------------------------------------------------------------ run
    async def run(self) -> None:
        log.info("liqhunter starting in %s mode, %s profile%s", self.mode.upper(), self.cfg.profile, " (DEMO data)" if self.demo else "")
        tasks = [self._tick_loop(), self._heat_loop(), self._heartbeat_loop()]
        if self.scalper:
            tasks.append(self._scalp_loop())
            log.info("micro-scalper on (paper) for %s", ", ".join(self.cfg.scalper.coins))
        runner = None
        try:
            runner = await self._status_server()
        except OSError as e:
            log.warning("status API not started on port %d: %s", self.cfg.status_port, e)
        if self.demo:
            from .demo import DemoMarket
            tasks.append(DemoMarket(self).run(self.stop))
        else:
            await self.bootstrap()
            subs = []
            for c in self.cfg.scanner.coins:
                subs += [{"type": "trades", "coin": c}, {"type": "l2Book", "coin": c},
                         {"type": "candle", "coin": c, "interval": "1m"}, {"type": "activeAssetCtx", "coin": c}]
            self.feed = WsFeed(self.cfg.network.resolved_ws(), subs, self.on_ws)
            tasks += [self.feed.run(), self.seed_leaderboard(),
                      refresh_loop(self.tracker, self.info, lambda: {c: m.px for c, m in self.markets.items()},
                                   self.stop)]
            if self.mode == "live":
                tasks.append(self._live_sync_loop())
        try:
            await asyncio.gather(*tasks)
        finally:
            await self.info.close()
            if runner:
                await runner.cleanup()

    # ------------------------------------------------------------------ snapshot for the TUI
    def snapshot(self) -> dict:
        now = time.time()
        st = self.ledger.stats(self.mode)
        eq = self.equity()
        coins = []
        for coin, m in self.markets.items():
            if m.px <= 0:
                continue
            board = {b["side"]: b for b in self.strategy.board(coin, m.px, m.depth_usd, self.tracker.liqs(coin))}
            rate, peak, burn_v = self.strategy.meter(coin, now)
            row = {"coin": coin, "mark": m.px, "chg1h": m.change_pct(3600), "depth": m.depth_usd,
                   "n_pos": len(self.tracker.by_coin.get(coin, {})), "rate": rate, "peak": peak, "burn": burn_v,
                   "state": {s: self.strategy.watch(coin, s).state for s in ("long", "short")},
                   "candles": [[c.t, c.o, c.h, c.l, c.c] for c in list(m.candles)[-90:]],
                   "bids": m.bids[:12], "asks": m.asks[:12],
                   "heat": [[t, mk, b] for t, mk, b in list(m.heat)[-60:]],
                   "sz_dec": m.sz_decimals}
            best = 0.0
            for side in ("long", "short"):
                b = board.get(side)
                if b:
                    row[side] = {"lo": b["band"].lo, "hi": b["band"].hi, "usd": b["band"].usd,
                                 "n": b["band"].n_positions, "dist": b["dist"], "pull": b["pull"]}
                    best = max(best, b["pull"])
            row["pull"] = best
            coins.append(row)
        coins.sort(key=lambda r: r["pull"], reverse=True)
        return {
            "now": now, "mode": self.mode, "demo": self.demo, "paused": self.paused, "halted": self.halted,
            "uptime": now - self.started,
            "ws": (self.feed.connected if self.feed else self.demo),
            "addrs": len(self.tracker.addrs), "tracked": self.tracker.n_positions,
            "refreshes": self.tracker.refreshes, "api_calls": self.info.calls,
            "wallet": {**st, "equity": eq, "equity_start": self.equity_start or eq, "upnl": self.upnl()},
            "equity_curve": list(self.equity_curve) + [(now, round(eq, 2))],
            "coins": coins,
            "outcomes": dict(self.strategy.outcomes),
            "traces": [t.__dict__ for t in list(self.strategy.traces)[:30]] +
                      [w.trace.__dict__ | {"outcome": w.state} for w in self.strategy.watches.values() if w.trace],
            "positions": [{"coin": p.coin, "side": "long" if p.is_long else "short", "size": p.size,
                           "entry": p.entry, "tp": p.tp, "sl": p.sl, "upnl": p.upnl(self.markets[p.coin].px),
                           "age": now - p.opened} for p in self.positions.values()],
            "recent": self.ledger.recent(self.mode, 15),
            "mmr": self.cfg.strategy.mmr,
            "cfg": {"min_burn": self.cfg.strategy.min_burn, "cool": self.cfg.strategy.rate_cool_ratio,
                    "risk_pct": self.cfg.strategy.risk_pct,
                    "lev": self.cfg.risk.leverage, "margin": self.cfg.strategy.size_is_margin,
                    "profile": self.cfg.profile},
            "logs": list(self.ring.buf)[-60:],
            "scalp": self.scalper.snapshot() if self.scalper else None,
        }
