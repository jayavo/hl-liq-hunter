"""Grid engine: market data in, grid decisions, paper fills or live orders out, plus the
status server the dashboard reads.

Phases:
  starting  waiting for the first prices
  waiting   no grid; re-arms when the trend filter allows
  running   grid orders resting
  cooldown  after a stop-out, waits risk.cooldown_min
  halted    daily loss limit hit, waits for 00:00 UTC
Pausing (key p) cancels the grid and flattens, then stays idle until resumed.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections import deque
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web

from .config import HL_MIN_NOTIONAL, AppCfg
from .grid import Book, Grid, round_size

log = logging.getLogger("hlgrid")


class RingHandler(logging.Handler):
    def __init__(self, n=300):
        super().__init__()
        self.lines: deque[str] = deque(maxlen=n)

    def emit(self, record):
        self.lines.append(f"{time.strftime('%H:%M:%S', time.localtime(record.created))} "
                          f"{record.levelname[0]} {record.getMessage()}")


def setup_logging(data_dir: str, to_stderr: bool) -> RingHandler:
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = RotatingFileHandler(Path(data_dir) / "hlgrid.log", maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if to_stderr:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
    ring = RingHandler()
    root.addHandler(ring)
    for noisy in ("aiohttp", "websockets", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return ring


def utc_day(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), timezone.utc).strftime("%Y-%m-%d")


class Engine:
    def __init__(self, cfg: AppCfg, ring: RingHandler, demo: bool = False):
        self.cfg = cfg
        self.ring = ring
        self.demo = demo
        self.mode = "paper" if demo else cfg.mode
        self.coin = cfg.grid.coin
        self.stop = asyncio.Event()
        self.started = time.time()
        self.phase = "starting"
        self.reason = "waiting for prices"
        self.paused = False
        self.cooldown_until = 0.0
        # market
        self.bid = self.ask = self.last = 0.0
        self.mark = 0.0
        self.funding_rate = 0.0
        self.sz_dec = 4
        self.closes: deque[tuple[int, float]] = deque(maxlen=1440)   # (minute ms, close)
        self.trades_seen = 0
        self.last_data = 0.0
        # trading state
        self.grid: Grid | None = None
        self.book = Book()
        self.stats = dict(trips=0, grid_profit=0.0, stops=0, stop_loss=0.0, fills=0, grids=0,
                          running_s=0.0, last_stop=None)
        self.fills: deque[dict] = deque(maxlen=200)
        self.equity_hist: deque[tuple[float, float]] = deque(maxlen=2016)   # 7 days at 5 min
        self.day = utc_day()
        self.day_start_equity = cfg.paper.start_equity
        self.live_equity: float | None = None
        self.protected = False
        self._resume: dict | None = None
        self._run_mark = 0.0
        self._last_funding_hour = int(time.time() // 3600)
        self.trader = None
        self.info = None
        self.ws = None
        self._state_path = Path(cfg.data_dir) / ("state.json" if self.mode == "paper" else "state-live.json")
        self._lock = asyncio.Lock()
        self._load()

    # ================================================================ persistence
    def _load(self) -> None:
        if not self._state_path.exists():
            return
        try:
            d = json.loads(self._state_path.read_text())
        except Exception as e:  # noqa: BLE001
            log.warning("state file unreadable (%s), starting fresh", e)
            return
        if d.get("coin") != self.coin:
            log.info("coin changed (%s -> %s), starting a fresh ledger", d.get("coin"), self.coin)
            return
        self.book = Book(**d["book"])
        self.stats.update(d.get("stats", {}))
        self.fills.extend(d.get("fills", []))
        self.equity_hist.extend(tuple(x) for x in d.get("equity_hist", []))
        if d.get("day") == utc_day():
            self.day_start_equity = d.get("day_start_equity", self.day_start_equity)
            if d.get("halted"):
                self.phase, self.reason = "halted", "daily loss limit (restored)"
        if self.mode == "paper" and d.get("grid"):
            self._resume = d["grid"]
        log.info("restored ledger: realised %+.2f, fees %.2f, %d round trips, %d stop-outs",
                 self.book.realised, self.book.fees, self.stats["trips"], self.stats["stops"])

    def save(self) -> None:
        d = dict(coin=self.coin, book=self.book.__dict__, stats=self.stats, fills=list(self.fills)[-100:],
                 equity_hist=list(self.equity_hist), day=self.day, day_start_equity=self.day_start_equity,
                 halted=self.phase == "halted",
                 grid=self.grid.to_dict() if (self.grid and self.mode == "paper") else None)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        os.replace(tmp, self._state_path)

    # ================================================================ numbers
    @property
    def mid(self) -> float:
        if self.bid and self.ask:
            return (self.bid + self.ask) / 2
        return self.last or self.mark

    def equity(self) -> float:
        if self.mode == "live" and self.live_equity is not None:
            return self.live_equity
        return self.cfg.paper.start_equity + self.book.net(self.mid or self.book.avg)

    def trend_move(self) -> float | None:
        """% move over the trend window, or None if not enough history yet."""
        w = int(self.cfg.risk.trend_window_min)
        if len(self.closes) < w or not self.mid:
            return None
        ref = self.closes[-w][1]
        return (self.mid / ref - 1) * 100

    # ================================================================ fills
    def apply_fill(self, idx: int, side: str, px: float, sz: float, fee_pct: float, kind: str = "grid") -> None:
        before = self.book.pos
        pnl = self.book.fill(side == "B", sz, px, fee_pct)
        fee = sz * px * fee_pct / 100
        if self.grid is not None and kind == "grid":
            self.grid.on_fill(idx, side)
        reduced = abs(self.book.pos) < abs(before) - 1e-12
        if kind == "grid":
            self.stats["fills"] += 1
            if reduced:
                self.stats["trips"] += 1
                self.stats["grid_profit"] += pnl
        self.fills.append(dict(ts=time.time(), side=side, px=px, sz=sz, level=idx, pnl=round(pnl, 4),
                               fee=round(fee, 4), kind=kind))
        log.info("%s %s %s %.6g @ %.6g%s  pos %+.6g", kind.upper(), "BUY" if side == "B" else "SELL", self.coin,
                 sz, px, f"  pnl {pnl:+.3f}" if reduced else "", self.book.pos)

    # ================================================================ grid lifecycle
    def _unit(self, px: float) -> float:
        u = round_size(self.cfg.grid.order_usd / px, self.sz_dec)
        step = 10 ** -self.sz_dec
        while u * px < HL_MIN_NOTIONAL:
            u = round(u + step, self.sz_dec)
        return u

    async def start_grid(self) -> None:
        g, r = self.cfg.grid, self.cfg.risk
        px = self.mid
        unit = self._unit(px)
        max_notional = unit * px * g.levels_per_side
        eq = self.equity()
        if max_notional / r.leverage > eq * 0.9:
            self.phase, self.reason = "waiting", f"grid needs ${max_notional / r.leverage:,.0f} margin, equity ${eq:,.0f}"
            return
        grid = Grid(px, g.spacing_pct, g.levels_per_side, unit, g.stop_beyond_levels, self.sz_dec, started=time.time())
        if self.mode == "live":
            await self.trader.prepare()
            self.grid = grid
            n = await self.trader.place(grid, sorted(grid.desired().items()))
            self.protected = await self.trader.place_stops(grid, self.sz_dec)
            log.info("live grid: %d/%d orders resting, exchange stops %s", n, 2 * g.levels_per_side,
                     "placed" if self.protected else "NOT placed")
        self.grid = grid
        self._run_mark = time.time()
        self.stats["grids"] += 1
        self.phase, self.reason = "running", ""
        log.info("GRID ON %s centre %.6g, %d levels each side every %.2f%%, %.6g %s (~$%.0f) per level, "
                 "stops %.6g / %.6g", self.coin, px, g.levels_per_side, g.spacing_pct, unit, self.coin,
                 unit * px, grid.lower_stop, grid.upper_stop)

    async def stop_grid(self, why: str, px: float | None = None, next_phase: str = "cooldown") -> None:
        """Cancel everything and flatten. px is the paper exit reference (stop price or mid)."""
        if self.grid is not None:
            self.stats["running_s"] += time.time() - self._run_mark
        eq0 = self.equity()
        px = px or self.mid
        if self.mode == "live" and self.trader is not None:
            try:
                await self.trader.cancel_all()
                res = await self.trader.flatten()
                if res:
                    fpx, fsz = res
                    side = "S" if self.book.pos > 0 else "B"
                    self.apply_fill(-1, side, fpx, fsz, self.cfg.fees.taker_pct, kind="stop")
            except Exception as e:  # noqa: BLE001
                log.error("live flatten failed: %s (check the exchange!)", e)
        elif self.book.pos:
            slip = self.cfg.fees.stop_slippage_pct / 100
            exit_px = px * (1 - slip) if self.book.pos > 0 else px * (1 + slip)
            self.apply_fill(-1, "S" if self.book.pos > 0 else "B", exit_px, abs(self.book.pos),
                            self.cfg.fees.taker_pct, kind="stop")
        had_grid = self.grid is not None
        self.grid = None
        self.protected = False
        if had_grid and next_phase == "cooldown":
            loss = eq0 - self.equity()
            self.stats["stops"] += 1
            self.stats["stop_loss"] += max(0.0, loss)
            self.stats["last_stop"] = dict(ts=time.time(), why=why, px=px)
            self.cooldown_until = time.time() + self.cfg.risk.cooldown_min * 60
        self.phase = next_phase
        self.reason = why
        log.warning("GRID OFF (%s) at %.6g, equity %.2f", why, px, self.equity())
        self.save()

    # ================================================================ market data
    def on_book(self, data: dict) -> None:
        lv = data.get("levels") or [[], []]
        if lv[0]:
            self.bid = float(lv[0][0]["px"])
        if lv[1]:
            self.ask = float(lv[1][0]["px"])
        self.last_data = time.time()

    async def on_trades(self, trades: list[dict]) -> None:
        self.last_data = time.time()
        for t in trades:
            px = float(t["px"])
            self.last = px
            self.trades_seen += 1
            if self.mode != "paper" or self.grid is None or self.phase != "running":
                continue
            for idx, side, lv in self.grid.cross(px, self.cfg.paper.fill_rule == "touch"):
                self.apply_fill(idx, side, lv, self.grid.unit, self.cfg.fees.maker_pct)
            why = self.grid.breached(px)
            if why:
                stop_px = self.grid.lower_stop if px <= self.grid.lower_stop else self.grid.upper_stop
                async with self._lock:
                    if self.grid is not None:
                        await self.stop_grid(f"price left range ({why})", stop_px)

    def on_ws(self, ch: str, data):
        if ch == "l2Book":
            self.on_book(data)
        elif ch == "trades":
            return self.on_trades(data)

    def add_close(self, minute_ms: int, close: float) -> None:
        if self.closes and self.closes[-1][0] == minute_ms:
            self.closes[-1] = (minute_ms, close)
        elif not self.closes or minute_ms > self.closes[-1][0]:
            self.closes.append((minute_ms, close))

    async def _rest_loop(self) -> None:
        """Candles every minute, mark price and funding every 5 minutes."""
        last_ctx = 0.0
        while not self.stop.is_set():
            try:
                if time.time() - last_ctx > 300 or not self.mark:
                    meta, ctxs = await self.info.meta_and_ctxs()
                    for a, c in zip(meta["universe"], ctxs):
                        if a["name"] == self.coin:
                            self.sz_dec = int(a["szDecimals"])
                            self.mark = float(c["markPx"])
                            self.funding_rate = float(c["funding"])
                            break
                    else:
                        log.error("coin %s not found on Hyperliquid perps", self.coin)
                    last_ctx = time.time()
                need = 1440 if not self.closes else 5
                for c in await self.info.candles_1m(self.coin, need):
                    self.add_close(int(c["t"]), float(c["c"]))
            except Exception as e:  # noqa: BLE001
                log.warning("REST refresh failed: %s", e)
            await self._sleep(60)

    async def _demo_market(self) -> None:
        """Synthetic choppy market with occasional trends, so the dashboard can be tried offline."""
        px = 3000.0
        self.sz_dec, self.mark, self.funding_rate = 4, px, 0.0000125
        now_min = int(time.time() // 60) * 60_000
        rnd = random.Random(7)
        hist = px
        for i in range(1440, 0, -1):
            hist *= 1 + rnd.gauss(0, 0.0004)
            self.add_close(now_min - i * 60_000, hist)
        anchor, drift, t_regime = px, 0.0, time.time() + 120
        while not self.stop.is_set():
            if time.time() > t_regime:
                drift = rnd.choice([0, 0, 0, 0.00025, -0.00025])
                t_regime = time.time() + rnd.uniform(60, 240)
                anchor = px
            anchor *= 1 + drift
            px += (anchor - px) * 0.08 + px * rnd.gauss(0, 0.0007)
            spread = px * 0.00005
            self.on_book({"levels": [[{"px": px - spread}], [{"px": px + spread}]]})
            await self.on_trades([{"px": px + rnd.uniform(-spread, spread) * 1.5, "sz": 0.1}])
            self.mark = px
            self.add_close(int(time.time() // 60) * 60_000, px)
            await asyncio.sleep(0.4)

    # ================================================================ live sync
    async def _live_sync(self) -> None:
        tr, grid = self.trader, self.grid
        open_oids = await tr.open_oids()
        gone = [o for o in list(tr.orders) if o not in open_oids]
        done = []
        for oid in gone:
            status, filled = await tr.status(oid)
            idx, side, px, sz = tr.orders.pop(oid)
            if status == "filled":
                done.append((idx, side, px, sz))
            elif filled > 0:
                log.warning("order %d %s ended %s after partial fill %.6g", oid, side, status, filled)
                self.book.fill(side == "B", filled, px, self.cfg.fees.maker_pct)
        done.sort(key=lambda f: -f[2] if f[1] == "B" else f[2])
        for idx, side, px, sz in done:
            self.apply_fill(idx, side, px, sz, self.cfg.fees.maker_pct)
        pos = await tr.position()
        units = round(pos / grid.unit) if grid.unit else 0
        if units != grid.units:
            log.warning("exchange position %.6g = %d units, grid thinks %d: re-syncing", pos, units, grid.units)
            grid.set_units(units)
        if abs(self.book.pos - pos) > grid.unit * 0.01:
            self.book.pos = pos
        if not self.protected:
            self.protected = await tr.place_stops(grid, self.sz_dec)
        desired = grid.desired()
        have = {(i, s): oid for oid, (i, s, _, _) in tr.orders.items()}
        stale = [oid for (i, s), oid in have.items() if desired.get(i) != s]
        await tr.cancel(stale)
        missing = [(i, s) for i, s in desired.items() if (i, s) not in have
                   and not (s == "B" and self.ask and grid.levels[i] >= self.ask)
                   and not (s == "S" and self.bid and grid.levels[i] <= self.bid)]
        if missing:
            await tr.place(grid, missing)

    # ================================================================ main loop
    async def _tick(self) -> None:
        now = time.time()
        r = self.cfg.risk
        if utc_day(now) != self.day:
            self.day = utc_day(now)
            self.day_start_equity = self.equity()
            if self.phase == "halted":
                self.phase, self.reason = "waiting", "new UTC day"
                log.info("new UTC day: daily loss limit reset")
        if not self.mid:
            return
        if self.phase == "starting":
            self.phase, self.reason = "waiting", ""
            if self._resume:
                g = Grid.from_dict(self._resume)
                self._resume = None
                if g.breached(self.mid) is None:
                    self.grid, self._run_mark = g, now
                    self.phase = "running"
                    log.info("resumed paper grid (centre %.6g, gap %d)", g.center, g.gap)
                elif self.book.pos:
                    await self.stop_grid("price left range while offline", self.mid, next_phase="waiting")
        # hourly funding on paper positions (longs pay positive rates)
        hour = int(now // 3600)
        if hour != self._last_funding_hour:
            self._last_funding_hour = hour
            if self.mode == "paper" and self.book.pos:
                pay = -self.book.pos * (self.mark or self.mid) * self.funding_rate
                self.book.funding += pay
                log.info("funding %+.4f on %+.6g %s (rate %.4f%%/h)", pay, self.book.pos, self.coin,
                         self.funding_rate * 100)
        eq = self.equity()
        if self.phase != "halted" and eq < self.day_start_equity - r.max_daily_loss_usd:
            await self.stop_grid(f"daily loss limit ${r.max_daily_loss_usd:.0f} hit", next_phase="halted")
            return
        if self.grid is not None and self.phase == "running":
            why = self.grid.breached(self.mid)
            if why:
                await self.stop_grid(f"price left range ({why})", self.mid)
                return
            if self.mode == "live" and now - getattr(self, "_last_sync", 0) >= self.cfg.live_poll_s:
                self._last_sync = now
                try:
                    await self._live_sync()
                except Exception as e:  # noqa: BLE001
                    log.warning("live sync failed: %s", e)
        if self.grid is None and self.phase in ("waiting", "cooldown") and not self.paused:
            if now < self.cooldown_until:
                self.phase = "cooldown"
                self.reason = f"after stop-out, {int((self.cooldown_until - now) / 60) + 1} min left"
                return
            mv = self.trend_move()
            if mv is None:
                self.phase, self.reason = "waiting", "collecting price history"
            elif abs(mv) > r.trend_max_pct:
                self.phase, self.reason = "waiting", f"trending: {mv:+.2f}% in {r.trend_window_min} min"
            elif now - self.last_data > 30 and not self.demo:
                self.phase, self.reason = "waiting", "market data stale"
            else:
                await self.start_grid()

    async def _loop(self) -> None:
        last_save = last_eq = last_beat = 0.0
        while not self.stop.is_set():
            try:
                async with self._lock:
                    await self._tick()
                now = time.time()
                if self.mode == "live" and self.trader and now - getattr(self, "_last_eq", 0) > 30:
                    self._last_eq = now
                    self.live_equity = await self.trader.account_value()
                if now - last_eq > 300 and self.mid:
                    last_eq = now
                    self.equity_hist.append((now, round(self.equity(), 4)))
                if now - last_save > 30:
                    last_save = now
                    self.save()
                if now - last_beat > 120:
                    last_beat = now
                    log.info("heartbeat: %s %s mid %.6g, equity %.2f, pos %+.6g, trips %d, stops %d",
                             self.phase, self.reason, self.mid, self.equity(), self.book.pos,
                             self.stats["trips"], self.stats["stops"])
            except Exception as e:  # noqa: BLE001
                log.exception("tick failed: %s", e)
            await self._sleep(1)

    async def _sleep(self, s: float) -> None:
        try:
            await asyncio.wait_for(self.stop.wait(), s)
        except asyncio.TimeoutError:
            pass

    # ================================================================ control + status
    async def control(self, action: str) -> None:
        async with self._lock:
            if action == "pause":
                self.paused = not self.paused
                if self.paused:
                    if self.grid is not None:
                        await self.stop_grid("paused by you", next_phase="waiting")
                    self.reason = "paused by you (press p to resume)"
                    log.info("paused")
                else:
                    self.reason = ""
                    log.info("resumed")
            elif action == "recenter":
                if self.grid is not None:
                    await self.stop_grid("re-centre requested", next_phase="waiting")
                self.cooldown_until = 0
            elif action == "rearm":
                self.cooldown_until = 0
                if self.phase == "halted":
                    self.phase = "waiting"
                    self.day_start_equity = self.equity()

    def snapshot(self) -> dict:
        g, cf = self.grid, self.cfg
        mid = self.mid
        grid = None
        if g is not None:
            grid = dict(center=g.center, levels=g.levels, gap=g.gap, n=g.n, unit=g.unit,
                        lower_stop=g.lower_stop, upper_stop=g.upper_stop, desired=g.desired(),
                        trip=g.trip_profit(cf.fees.maker_pct),
                        worst=g.worst_stop_loss(cf.fees.maker_pct, cf.fees.taker_pct, cf.fees.stop_slippage_pct),
                        started=g.started)
        running = self.stats["running_s"] + (time.time() - self._run_mark if g is not None else 0)
        return dict(
            coin=self.coin, mode=self.mode, demo=self.demo, phase=self.phase, reason=self.reason,
            paused=self.paused, protected=self.protected, uptime=time.time() - self.started,
            mid=mid, bid=self.bid, ask=self.ask, mark=self.mark, funding=self.funding_rate,
            trend=self.trend_move(), trend_max=cf.risk.trend_max_pct, trend_window=cf.risk.trend_window_min,
            closes=[c for _, c in list(self.closes)[-240:]],
            equity=self.equity(), start_equity=cf.paper.start_equity, day_start=self.day_start_equity,
            daily_limit=cf.risk.max_daily_loss_usd,
            book=dict(pos=self.book.pos, avg=self.book.avg, realised=self.book.realised, fees=self.book.fees,
                      funding=self.book.funding, upnl=self.book.upnl(mid) if mid else 0.0),
            stats=dict(self.stats, running_s=running), grid=grid, cfg=dict(
                spacing=cf.grid.spacing_pct, levels=cf.grid.levels_per_side, order_usd=cf.grid.order_usd,
                maker=cf.fees.maker_pct, taker=cf.fees.taker_pct, cooldown=cf.risk.cooldown_min),
            fills=list(self.fills)[-30:], equity_hist=[e for _, e in self.equity_hist][-200:],
            trades_seen=self.trades_seen, data_age=time.time() - self.last_data if self.last_data else None,
            ws=dict(connected=getattr(self.ws, "connected", self.demo), reconnects=getattr(self.ws, "reconnects", 0)),
            log=list(self.ring.lines)[-60:],
        )

    async def _serve(self) -> web.AppRunner:
        app = web.Application()

        async def state(_):
            return web.json_response(self.snapshot())

        async def ctl(req):
            await self.control(req.query.get("action", ""))
            return web.json_response({"ok": True})

        app.router.add_get("/state", state)
        app.router.add_post("/control", ctl)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.cfg.status_port).start()
        return runner

    # ================================================================ run
    async def run(self) -> None:
        log.info("hlgrid starting: %s %s mode%s, status port %d", self.coin, self.mode.upper(),
                 " (demo data)" if self.demo else "", self.cfg.status_port)
        runner = None
        try:
            runner = await self._serve()
        except OSError as e:
            log.warning("status server not started (%s); is another hlgrid running?", e)
        tasks = [asyncio.create_task(self._loop())]
        if self.demo:
            tasks.append(asyncio.create_task(self._demo_market()))
        else:
            from .hlapi import InfoClient, WsFeed
            self.info = InfoClient(self.cfg.api_url, 600)
            if self.mode == "live":
                key, acct = os.environ.get("HL_SECRET_KEY", ""), os.environ.get("HL_ACCOUNT_ADDRESS", "")
                if not key or not acct:
                    raise ValueError('mode = "live" needs HL_SECRET_KEY and HL_ACCOUNT_ADDRESS in .env')
                from .live import LiveTrader
                self.trader = await asyncio.to_thread(LiveTrader, self.cfg.api_url, key, acct, self.coin,
                                                      self.cfg.risk.leverage)
                await self.trader.cancel_all()
                pos = await self.trader.position()
                if abs(pos) > 0:
                    log.warning("live start: found %+.6g %s left over, closing it", pos, self.coin)
                    self.book.pos = pos
                    await self.stop_grid("closing leftover position at start", next_phase="waiting")
                self.live_equity = await self.trader.account_value()
                self.day_start_equity = self.live_equity
            self.ws = WsFeed(self.cfg.ws_url, [{"type": "l2Book", "coin": self.coin},
                                               {"type": "trades", "coin": self.coin}], self.on_ws)
            tasks += [asyncio.create_task(self.ws.run()), asyncio.create_task(self._rest_loop())]
        try:
            await self.stop.wait()
        finally:
            if self.mode == "live" and self.grid is not None:
                # leave nothing working on the exchange when the bot is stopped on purpose
                await self.stop_grid("bot stopped", next_phase="waiting")
            self.save()
            if self.ws:
                self.ws.stop()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.info:
                await self.info.close()
            if runner:
                await runner.cleanup()
            log.info("hlgrid stopped")

