"""The bot: every minute read funding, prices and books from Hyperliquid, collect funding on
open pairs, close pairs whose funding has faded (or whose short is in danger), and open the
best-paying new pairs. State survives restarts; a small local HTTP port feeds the dashboard."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiohttp import web

from .config import AppCfg
from .executor import ExecError, LiveExecutor, PaperExecutor
from .ledger import Ledger
from .market import Pair, apr, spread_pct
from .strategy import (Candidate, avg_rate, exit_reason, expected_rate, price_in, screen, should_rotate,
                       slot_notional)

log = logging.getLogger("fundbot")
HOUR_MS = 3_600_000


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
    fh = RotatingFileHandler(Path(data_dir) / "fundbot.log", maxBytes=5_000_000, backupCount=3)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if to_stderr:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
    ring = RingHandler()
    root.addHandler(ring)
    for noisy in ("aiohttp", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return ring


def make_executor(cfg: AppCfg):
    """Live needs mode=live AND keys AND FUNDBOT_CONFIRM_LIVE=yes. Anything missing -> paper."""
    if cfg.mode != "live":
        return PaperExecutor(cfg), ""
    key, acct = os.environ.get("HL_SECRET_KEY", ""), os.environ.get("HL_ACCOUNT_ADDRESS", "")
    if os.environ.get("FUNDBOT_CONFIRM_LIVE", "").lower() != "yes":
        return PaperExecutor(cfg), "mode=live but FUNDBOT_CONFIRM_LIVE=yes is not set: staying in PAPER"
    if not key.startswith("0x") or not acct.startswith("0x") or "YOUR" in key:
        return PaperExecutor(cfg), "mode=live but HL_SECRET_KEY / HL_ACCOUNT_ADDRESS missing: staying in PAPER"
    return LiveExecutor(cfg, key, acct), ""


class Engine:
    def __init__(self, cfg: AppCfg, ring: RingHandler, demo: bool = False, info=None, executor=None):
        self.cfg, self.ring, self.demo = cfg, ring, demo
        self.stop = asyncio.Event()
        self.paused = False
        self.warning = ""
        if executor is None:
            executor, self.warning = (PaperExecutor(cfg), "") if demo else make_executor(cfg)
        self.ex = executor
        self.ledger_dir = str(Path(cfg.data_dir) / self.ex.mode)
        self.ledger = Ledger.load(self.ledger_dir, cfg.capital.start_usd)
        self.info = info
        self.pairs: dict[str, Pair] = {}
        self.history: dict[str, list[tuple[int, float]]] = {}
        self.last_hist = 0.0
        self.cands: list[Candidate] = []
        self.last_cycle = 0.0
        self.cycles = 0
        self.balances: dict | None = None
        self.started = time.time()

    # ------------------------------------------------------------------ helpers
    def marks(self) -> dict[str, tuple[float, float]]:
        return {c: (p.spot_px, p.perp_px) for c, p in self.pairs.items()}

    def equity(self) -> float:
        return self.ledger.equity(self.marks())

    def _merge_history(self, coin: str, rows: list[tuple[int, float]]) -> None:
        old = {t: r for t, r in self.history.get(coin, [])}
        old.update(rows)
        cut = int(time.time() * 1000) - 80 * HOUR_MS
        self.history[coin] = sorted((t, r) for t, r in old.items() if t >= cut)

    async def _books(self, p: Pair) -> tuple[dict, dict]:
        sb, pb = await asyncio.gather(self.info.book(p.spot_name), self.info.book(p.coin))
        return sb, pb

    # ------------------------------------------------------------------ one cycle
    async def cycle(self) -> None:
        (pm, pc), (sm, sc) = await asyncio.gather(self.info.perps(), self.info.spots())
        from .market import build_pairs
        pairs = build_pairs(pm, pc, sm, sc, self.cfg.scan.spot_alias, self.cfg.entry.max_price_gap_pct)
        held = set(self.ledger.positions)
        want, skip = set(self.cfg.scan.coins), set(self.cfg.scan.exclude)
        self.pairs = {c: p for c, p in pairs.items() if c in held or ((not want or c in want) and c not in skip)}
        if isinstance(self.ex, LiveExecutor):
            self.ex.pair_lookup = self.pairs
        now_ms = int(time.time() * 1000)

        if time.time() - self.last_hist >= self.cfg.scan.history_every_s:
            top = sorted(self.pairs.values(), key=lambda p: -p.funding_hr)[: self.cfg.scan.history_top_n]
            for c in {p.coin for p in top} | held:
                try:
                    self._merge_history(c, await self.info.funding_history(c, now_ms - 74 * HOUR_MS))
                except Exception as e:  # noqa: BLE001
                    log.warning("funding history %s: %s", c, e)
            self.last_hist = time.time()

        await self._accrue(now_ms)
        await self._reconcile()
        await self._exits(now_ms)
        await self._entries(now_ms)
        if self.ex.mode == "live":
            try:
                self.balances = await self.ex.balances()
                L = self.ledger
                if not L.positions and not L.closed and L.funding_total == 0:
                    # fresh live ledger: measure from the real account (spot USDC + perp account value)
                    L.start = L.cash = self.balances.get("USDC", 0.0) + self.balances.get("perp_value", 0.0)
            except Exception as e:  # noqa: BLE001
                log.warning("balance read failed: %s", e)
        self.ledger.save(self.ledger_dir)
        self.last_cycle = time.time()
        self.cycles += 1

    async def _accrue(self, now_ms: int) -> None:
        """Credit each hourly funding payment once Hyperliquid has published it."""
        for coin, pos in list(self.ledger.positions.items()):
            due = (pos.last_funding_ms // HOUR_MS + 1) * HOUR_MS + 20_000
            if now_ms < due:
                continue
            try:
                rows = await self.info.funding_history(coin, pos.last_funding_ms + 1)
            except Exception as e:  # noqa: BLE001
                log.warning("funding fetch %s: %s", coin, e)
                continue
            self._merge_history(coin, rows)
            p = self.pairs.get(coin)
            oracle = p.oracle_px if p else pos.perp_entry
            got, n = 0.0, 0
            for t, rate in rows:
                if t > pos.last_funding_ms:
                    amt = pos.qty * oracle * rate     # positive rate: longs pay, our short receives
                    self.ledger.add_funding(coin, t, rate, amt, self.ledger_dir)
                    got, n = got + amt, n + 1
            if n:
                log.info("funding %s: %+.4f USD from %d payment%s (%.1f%% APR), total %.4f", coin, got, n,
                         "s" if n > 1 else "", apr(sum(r for t, r in rows[-n:]) / n), pos.funding)

    async def _reconcile(self) -> None:
        """Live only: if the short vanished on the exchange (stop fired / liquidated), sell the spot."""
        sizes = await self.ex.perp_sizes()
        if sizes is None:
            return
        for coin, pos in list(self.ledger.positions.items()):
            if sizes.get(coin, 0) >= 0:
                log.error("%s short is gone on the exchange (stop fired?): selling the spot leg", coin)
                p = self.pairs.get(coin)
                await self._close(coin, "short closed on exchange", p)

    async def _close(self, coin: str, reason: str, p: Pair | None) -> None:
        pos = self.ledger.positions[coin]
        sb = pb = None
        if p:
            try:
                sb, pb = await self._books(p)
            except Exception as e:  # noqa: BLE001
                log.warning("book read for close %s: %s", coin, e)
        sm = p.spot_px if p else pos.spot_entry
        fm = p.perp_px if p else pos.perp_entry
        try:
            sp, fp, fees = await self.ex.close(pos, sb, pb, sm, fm)
        except Exception as e:  # noqa: BLE001
            log.error("CLOSE %s failed: %s (will retry next cycle)", coin, e)
            return
        rec = self.ledger.close(coin, sp, fp, fees, reason, self.ledger_dir)
        log.info("CLOSE %s after %.1fh: funding %+.2f, fees %.2f, price %+.2f, net %+.2f USD (%s)",
                 coin, rec["held_h"], rec["funding"], rec["fees"], rec["price_pnl"], rec["pnl"], reason)

    def _held_rate(self, coin: str, now_ms: int) -> float:
        p = self.pairs.get(coin)
        return expected_rate(self.history.get(coin, []), p.funding_hr if p else 0.0, now_ms)

    async def _exits(self, now_ms: int) -> None:
        for coin, pos in list(self.ledger.positions.items()):
            p = self.pairs.get(coin)
            if not p:
                log.warning("%s missing from market data this cycle; holding", coin)
                continue
            recent = avg_rate(self.history.get(coin, []), self.cfg.exit.window_h, now_ms)
            why = exit_reason(self.cfg, pos.held_h(), recent, p.perp_px, pos.liq_px, pos.stop_px)
            if why:
                await self._close(coin, why, p)

    async def _entries(self, now_ms: int) -> None:
        cfg = self.cfg
        notional = slot_notional(cfg, self.equity())
        held = set(self.ledger.positions)
        cands = [screen(cfg, p, self.history.get(c), now_ms, notional)
                 for c, p in self.pairs.items() if c not in held]
        cands.sort(key=lambda c: -c.exp_rate)
        # price in the best few that pass the cheap checks
        priced = 0
        for c in cands:
            if not c.ok or priced >= 4:
                continue
            try:
                sb, pb = await self._books(c.pair)
            except Exception as e:  # noqa: BLE001
                c.reasons.append("book error")
                log.warning("book %s: %s", c.pair.coin, e)
                continue
            price_in(cfg, c, spread_pct(sb), spread_pct(pb))
            c._books = (sb, pb)  # type: ignore[attr-defined]
            priced += 1
        self.cands = cands[:30]
        if self.paused:
            return
        ready = [c for c in cands if c.ok and c.cost_pct is not None]
        for c in ready:
            free = cfg.capital.max_positions - len(self.ledger.positions)
            if free <= 0:
                weakest = min(self.ledger.positions, key=lambda k: self._held_rate(k, now_ms))
                pos = self.ledger.positions[weakest]
                if not should_rotate(cfg, self._held_rate(weakest, now_ms), pos.held_h(), c):
                    break
                await self._close(weakest, f"rotate to {c.pair.coin}", self.pairs.get(weakest))
                if weakest in self.ledger.positions:
                    break
            lev = max(1, min(cfg.capital.leverage, c.pair.max_lev))
            need = notional * (1 + 1 / lev) * 1.01
            if self.ex.mode == "paper" and self.ledger.cash < need:
                notional = self.ledger.cash / (1 + 1 / lev) / 1.01
                if notional < cfg.capital.min_leg_usd:
                    break
            try:
                pos = await self.ex.open(c.pair, notional, *c._books, c.exp_apr)  # type: ignore[attr-defined]
            except ExecError as e:
                log.warning("OPEN %s skipped: %s", c.pair.coin, e)
                continue
            self.ledger.open(pos, self.ledger_dir)
            log.info("OPEN %s: %.6g @ spot %.6g / perp %.6g (%s x%d), expect %.1f%% APR, fees %.2f, "
                     "breakeven %.0fh, stop %.6g", c.pair.coin, pos.qty, pos.spot_entry, pos.perp_entry,
                     self.ex.mode, lev, c.exp_apr, pos.fees, c.breakeven_h, pos.stop_px)

    # ------------------------------------------------------------------ loops
    async def _loop(self):
        while not self.stop.is_set():
            try:
                await self.cycle()
            except Exception as e:  # noqa: BLE001
                log.warning("cycle error: %s", e)
            await self._sleep(self.cfg.scan.cycle_s)

    async def _heartbeat(self):
        while not self.stop.is_set():
            await self._sleep(600)
            L = self.ledger
            log.info("heartbeat: %d pairs open, equity $%.2f (start $%.2f), funding $%.2f, fees $%.2f",
                     len(L.positions), self.equity(), L.start, L.funding_total, L.fees_total)

    async def _sleep(self, s: float):
        try:
            await asyncio.wait_for(self.stop.wait(), timeout=s)
        except asyncio.TimeoutError:
            pass

    async def control(self, action: str) -> None:
        if action == "pause":
            self.paused = not self.paused
            log.info("new entries %s", "PAUSED" if self.paused else "RESUMED")
        elif action == "closeall":
            for coin in list(self.ledger.positions):
                await self._close(coin, "manual close-all", self.pairs.get(coin))
            self.paused = True
            self.ledger.save(self.ledger_dir)
            log.info("all pairs closed; entries paused (press p to resume)")

    async def _status_server(self):
        app = web.Application()

        async def state(_):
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
        if self.warning:
            log.error(self.warning)
        log.info("fundbot starting in %s mode, %d slots x%d leverage%s", self.ex.mode.upper(),
                 self.cfg.capital.max_positions, self.cfg.capital.leverage, " [DEMO data]" if self.demo else "")
        runner = None
        try:
            runner = await self._status_server()
        except OSError as e:
            log.warning("status port %d busy (%s); dashboard attach disabled", self.cfg.status_port, e)
        if self.info is None:
            if self.demo:
                from .demo import FakeInfo
                self.info = FakeInfo()
            else:
                from .hl import Info
                self.info = Info(self.cfg.api_url)
        tasks = [asyncio.create_task(c()) for c in (self._loop, self._heartbeat)]
        await self.stop.wait()
        for t in tasks:
            t.cancel()
        if hasattr(self.info, "close"):
            await self.info.close()
        if runner:
            await runner.cleanup()

    # ------------------------------------------------------------------ dashboard data
    def snapshot(self) -> dict:
        L, now_ms = self.ledger, int(time.time() * 1000)
        pos = []
        for c, p in L.positions.items():
            pr = self.pairs.get(c)
            s, f = (pr.spot_px, pr.perp_px) if pr else (p.spot_entry, p.perp_entry)
            h = self.history.get(c, [])
            pos.append(dict(coin=c, qty=p.qty, notional=round(p.qty * s, 2), held_h=round(p.held_h(), 1),
                            funding=round(p.funding, 4), payments=p.payments, fees=round(p.fees, 4),
                            price_pnl=round(p.value(s, f) - p.cost(), 4), exp_apr=round(p.exp_apr, 1),
                            now_apr=round(pr.now_apr, 1) if pr else None,
                            avg_apr=round(apr(avg_rate(h, self.cfg.exit.window_h, now_ms) or 0), 1),
                            liq_dist=round((p.liq_px / f - 1) * 100, 1), stop_dist=round((p.stop_px / f - 1) * 100, 1),
                            basis=round((f / s - 1) * 100, 3)))
        cands = [dict(coin=c.pair.coin, token=c.pair.spot_token, now_apr=round(c.pair.now_apr, 1),
                      exp_apr=round(c.exp_apr, 1), a24=round(apr(c.a24), 1) if c.a24 is not None else None,
                      a72=round(apr(c.a72), 1) if c.a72 is not None else None,
                      spot_vol=c.pair.spot_vol_usd, breakeven_h=None if c.breakeven_h is None or c.breakeven_h == float("inf")
                      else round(c.breakeven_h, 1), ok=c.ok, why=", ".join(c.reasons)) for c in self.cands[:20]]
        eq = self.equity()
        return dict(
            now=time.time(), started=self.started, mode=self.ex.mode, demo=self.demo, paused=self.paused,
            warning=self.warning, last_cycle=self.last_cycle, cycles=self.cycles, pairs=len(self.pairs),
            api_calls=getattr(self.info, "calls", 0), api_errors=getattr(self.info, "errors", 0),
            wallet=dict(start=L.start, equity=round(eq, 2), cash=round(L.cash, 2), funding=round(L.funding_total, 4),
                        fees=round(L.fees_total, 4), realised=round(L.realised, 4), pnl=round(eq - L.start, 4),
                        since=L.started, open=len(L.positions), slots=self.cfg.capital.max_positions,
                        lev=self.cfg.capital.leverage, balances=self.balances),
            positions=pos, cands=cands, closed=L.closed[-10:], log=list(self.ring.lines)[-60:],
        )
