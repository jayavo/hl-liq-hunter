"""Engine: finds the next races, polls their prices, runs the trader, settles results and serves its state to
the dashboard on a local-only port."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

import aiohttp
from aiohttp import web

from .bfapi import BetfairError, BfApi
from .broker import LiveBroker, PaperBroker
from .config import AppCfg
from .demo import DemoExchange
from .ledger import Ledger
from .market import Market, apply_book, from_catalogue
from .trader import Trader, green_value

log = logging.getLogger("bfbot")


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
    fh = RotatingFileHandler(Path(data_dir) / "bfbot.log", maxBytes=5_000_000, backupCount=3)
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
        self.cfg, self.ring, self.demo = cfg, ring, demo
        self.stop = asyncio.Event()
        self.wake = asyncio.Event()
        self.paused = False
        self.started = time.time()
        self.markets: dict[str, Market] = {}
        self.active: list[str] = []
        self.ledger = Ledger(cfg.data_dir, cfg.commission)
        self.api = None
        self.trader: Trader | None = None
        self.login_ok = False
        self.login_error = ""
        self.live_block = ""
        self.loss_hit = False
        self.loss_day = ""
        self.balance: float | None = None
        self.exposure: float | None = None
        self.errors = 0
        self.last_poll = 0.0
        self._t = dict(cat=0.0, keep=time.time(), funds=0.0, settle=0.0, beat=time.time())

    @property
    def is_live(self) -> bool:
        return self.cfg.live and not self.demo

    # ------------------------------------------------------------------ lifecycle
    async def run(self) -> None:
        runner = await self._serve()
        try:
            async with aiohttp.ClientSession() as s:
                if self.demo:
                    self.api = DemoExchange()
                else:
                    self.api = BfApi(s, self.cfg.app_key, self.cfg.username, self.cfg.password,
                                     self.cfg.cert_file, self.cfg.key_file)
                broker = LiveBroker(self.api) if self.is_live else PaperBroker(self.cfg.paper.fill)
                self.trader = Trader(self.cfg, broker)
                self.trader.on_close = lambda t: self.ledger.add_trade(t, broker.kind)
                mode = "LIVE (real money)" if self.is_live else "PAPER (no real bets)"
                log.info("bfbot started: %s%s, £%.2f stake, races %s %s", mode, " DEMO DATA" if self.demo else "",
                         self.cfg.risk.stake, "/".join(self.cfg.markets.countries), "/".join(self.cfg.markets.market_types))
                if self.cfg.mode == "live" and not self.cfg.live_ok:
                    log.warning('mode = "live" but LIVE_TRADING=I_UNDERSTAND is not in .env, so staying in PAPER mode')
                await self._loop(s, session_ok=True)
        finally:
            if runner:
                await runner.cleanup()

    async def _login(self) -> bool:
        if self.demo:
            self.login_ok = True
            return True
        if not self.cfg.has_login:
            self.login_error = "no Betfair login yet: run bflogin"
            return False
        try:
            await self.api.login()
            self.login_ok, self.login_error = True, ""
            return True
        except BetfairError as e:
            self.login_ok, self.login_error = False, str(e)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            self.login_ok, self.login_error = False, f"network: {e}"
        log.warning("Betfair login failed: %s", self.login_error)
        return False

    async def _sleep(self, s: float) -> None:
        self.wake.clear()
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=s)
        except asyncio.TimeoutError:
            pass

    async def _loop(self, s, session_ok: bool) -> None:
        backoff = 30
        while not self.stop.is_set():
            if not self.login_ok:
                if not await self._login():
                    await self._sleep(600 if "RESTRICTED" in self.login_error or "no Betfair login" in self.login_error
                                      else backoff)
                    backoff = min(600, backoff * 2)
                    continue
                backoff = 30
            t0 = time.time()
            try:
                await self.tick(t0)
            except BetfairError as e:
                self.errors += 1
                log.warning("Betfair error: %s", e)
                if e.code in ("INVALID_SESSION_INFORMATION", "NO_SESSION", "INVALID_APP_KEY"):
                    self.login_ok = False
                    if e.code == "INVALID_APP_KEY":
                        self.login_error = "INVALID_APP_KEY: check BF_APP_KEY (run bflogin)"
                await self._sleep(5)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                self.errors += 1
                log.warning("network error: %s", e)
                await self._sleep(5)
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                log.exception("loop error: %s", e)
                await self._sleep(5)
            await self._sleep(max(0.05, self.cfg.poll_s - (time.time() - t0)))

    # ------------------------------------------------------------------ one cycle
    async def tick(self, now: float) -> None:
        cfg, tr = self.cfg, self.trader
        self.ledger.roll_day()
        if now - self._t["cat"] > 60:
            await self.refresh_catalogue()
            self._t["cat"] = now
        if not self.demo and now - self._t["keep"] > 900:
            await self.api.keep_alive()
            self._t["keep"] = now
        if self.is_live and now - self._t["funds"] > 60:
            f = await self.api.get_account_funds()
            self.balance, self.exposure = f.get("availableToBetBalance"), f.get("exposure")
            self._t["funds"] = now

        want = [m for m in sorted(self.markets.values(), key=lambda x: x.start)
                if -120 < m.secs_to_off(now) <= cfg.strategy.window_start_s + 30 and m.status != "CLOSED"]
        ids = [m.id for m in want[: cfg.markets.max_markets]]
        ids += [t.market_id for t in tr.open.values() if t.market_id not in ids]
        self.active = ids
        if ids:
            for b in await self.api.list_market_book(ids):
                m = self.markets.get(b["marketId"])
                if m:
                    apply_book(m, b, now)
            self.last_poll = now
        if self.is_live and any(self.markets[i].delayed for i in ids if i in self.markets):
            if not self.live_block:
                log.error("LIVE trading blocked: this app key gets DELAYED prices. Use the live app key.")
            self.live_block = "delayed prices: live key needed"
        await tr.broker.sync(self.markets)
        self._risk_check()
        allow = not self.paused and not self.loss_hit and not self.live_block
        for i in ids:
            m = self.markets.get(i)
            if m and m.updated >= now - 1:
                await tr.step(m, now, allow)
        if now - self._t["settle"] > 20:
            await self.settle(now)
            self._t["settle"] = now
        if now - self._t["beat"] > 300:
            st = self.ledger.today
            log.info("heartbeat: %d races watched, %d open trades, today %+.2f net over %d trades",
                     len(ids), len(tr.open), st["net"], st["trades"])
            self._t["beat"] = now

    def _risk_check(self) -> None:
        if self.loss_day == self.ledger.day:
            self.loss_hit = True
            return
        self.loss_hit = False
        tot = self.ledger.today["net"] + self.ledger.pending_value() + self.trader.open_value(self.markets)
        if tot <= -abs(self.cfg.risk.daily_loss_limit):
            self.loss_day, self.loss_hit = self.ledger.day, True
            log.warning("daily loss limit reached (%+.2f): no new trades until tomorrow", tot)

    async def refresh_catalogue(self) -> None:
        mc = self.cfg.markets
        cat = await self.api.list_market_catalogue(mc.event_type_id, mc.countries, mc.market_types)
        now = time.time()
        for c in cat:
            if c["marketId"] in self.markets or len(c.get("runners", [])) < mc.min_runners:
                continue
            self.markets[c["marketId"]] = from_catalogue(c)
        keep = set(self.ledger.pending) | {t.market_id for t in self.trader.open.values()}
        for k in [k for k, m in self.markets.items() if m.start < now - 3 * 3600 and k not in keep]:
            del self.markets[k]

    async def settle(self, now: float) -> None:
        pend = list(self.ledger.pending.values())
        if not pend:
            return
        busy = {t.market_id for t in self.trader.open.values()}
        ids = [p.market_id for p in pend if p.market_id not in busy
               and (p.market_id not in self.markets or self.markets[p.market_id].secs_to_off(now) < 0)]
        if not ids:
            return
        books = {b["marketId"]: b for b in await self.api.list_market_book(list(dict.fromkeys(ids))[:40], depth=1)}
        for i in ids:
            b = books.get(i)
            winner = None
            if b:
                winner = next((int(r["selectionId"]) for r in b.get("runners", []) if r.get("status") == "WINNER"), None)
                if b.get("status") != "CLOSED" and winner is None and now - self.ledger.pending[i].closed_at < 3 * 3600:
                    continue
            elif now - self.ledger.pending[i].closed_at < 3 * 3600:
                continue
            res = self.ledger.settle(i, winner)
            if res and self.cfg.telegram_token:
                await self._telegram(f"{res['name']}: net {res['net']:+.2f} (today {self.ledger.today['net']:+.2f})")

    async def _telegram(self, text: str) -> None:
        if not (self.cfg.telegram_token and self.cfg.telegram_chat):
            return
        url = f"https://api.telegram.org/bot{self.cfg.telegram_token}/sendMessage"
        try:
            async with aiohttp.ClientSession() as s:
                await s.post(url, json={"chat_id": self.cfg.telegram_chat, "text": "bfbot " + text},
                             timeout=aiohttp.ClientTimeout(total=10))
        except Exception as e:  # noqa: BLE001
            log.warning("telegram failed: %s", e)

    # ------------------------------------------------------------------ control + state
    async def control(self, action: str) -> None:
        if action == "pause":
            self.paused = not self.paused
            log.info("trading %s", "PAUSED (open trades are still managed)" if self.paused else "resumed")
        elif action == "flatten":
            if self.trader:
                self.trader.flatten_all = not self.trader.flatten_all
                log.info("flatten %s", "ON: closing all trades, no new ones" if self.trader.flatten_all else "off")
        elif action == "refresh":
            self._t["cat"] = 0
        self.wake.set()

    def snapshot(self) -> dict:
        now = time.time()
        tr = self.trader
        races = []
        for m in sorted(self.markets.values(), key=lambda x: x.start):
            if m.secs_to_off(now) < -600 and m.id not in self.ledger.pending:
                continue
            state = ("trading" if m.id in self.active and m.secs_to_off(now) > 0 else
                     "settling" if m.id in self.ledger.pending else
                     "in-play" if m.inplay else ("closed" if m.status == "CLOSED" else
                                                 ("off" if m.secs_to_off(now) <= 0 else "")))
            races.append(dict(id=m.id, name=m.name, start=m.start, secs=m.secs_to_off(now), state=state,
                              runners=len(m.active_runners()), matched=m.total_matched,
                              trades=tr.per_market.get(m.id, 0) if tr else 0))
            if len(races) >= 14:
                break
        focus = None
        live_ids = [i for i in self.active if i in self.markets and self.markets[i].secs_to_off(now) > 0]
        if live_ids:
            m = self.markets[live_ids[0]]
            sig = tr.signals.get(m.id, {}) if tr else {}
            pos = {}
            for t in (tr.open.values() if tr else []):
                if t.market_id == m.id:
                    pos[t.sel] = t
            rows = []
            for r in sorted(m.active_runners(), key=lambda x: x.best_back or 999)[:10]:
                mom = r.momentum(self.cfg.strategy.lookback_s, now)
                t = pos.get(r.sel)
                rows.append(dict(name=r.name, back=r.best_back, back_sz=r.back[0][1] if r.back else 0,
                                 lay=r.best_lay, lay_sz=r.lay[0][1] if r.lay else 0, wom=r.wom, mom=mom,
                                 signal=sig.get(r.sel, ""), pos=f"{t.side} {t.entry:.2f}" if t else ""))
            focus = dict(name=m.name, secs=m.secs_to_off(now), matched=m.total_matched, delayed=m.delayed,
                         status="in-play" if m.inplay else m.status, rows=rows)

        def tdict(t):
            w, lo = t.pnl()
            m = self.markets.get(t.market_id)
            r = m.runners.get(t.sel) if m else None
            val = green_value(w, lo, r.best_back if r else None, r.best_lay if r else None) if r else (w + lo) / 2
            return dict(id=t.id, race=t.market, runner=t.runner, side=t.side, stake=t.stake, entry=t.entry,
                        target=t.target, state=t.state, reason=t.reason, age=(t.closed or now) - t.opened,
                        if_wins=w, if_loses=lo, value=val if t.state != "closed" else (w + lo) / 2, closed=t.closed)

        delayed = any(self.markets[i].delayed for i in self.active if i in self.markets)
        return dict(
            mode="live" if self.is_live else "paper", demo=self.demo, paused=self.paused,
            flatten=bool(tr and tr.flatten_all), login_ok=self.login_ok, login_error=self.login_error,
            login_kind=getattr(self.api, "login_kind", ""), has_login=self.cfg.has_login or self.demo,
            live_block=self.live_block, loss_hit=self.loss_hit, delayed=delayed,
            balance=self.balance, exposure=self.exposure, errors=self.errors,
            calls=getattr(self.api, "calls", 0), uptime=now - self.started, last_poll=self.last_poll,
            today=dict(self.ledger.today), total=dict(self.ledger.total),
            pending=self.ledger.pending_value(), pending_races=len(self.ledger.pending),
            open_value=tr.open_value(self.markets) if tr else 0.0,
            stake=self.cfg.risk.stake, loss_limit=self.cfg.risk.daily_loss_limit, commission=self.cfg.commission,
            races=races, focus=focus,
            open=[tdict(t) for t in (tr.open.values() if tr else [])],
            recent=[tdict(t) for t in (list(tr.closed)[:15] if tr else [])],
            log=list(self.ring.lines)[-60:],
        )

    async def _serve(self):
        if not self.cfg.status_port:
            return None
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
        try:
            await web.TCPSite(runner, "127.0.0.1", self.cfg.status_port).start()   # localhost only
        except OSError as e:
            log.warning("status port %d busy (%s); dashboard attach disabled", self.cfg.status_port, e)
            await runner.cleanup()
            return None
        return runner
