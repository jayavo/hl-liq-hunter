"""Pre-off scalping strategy and trade lifecycle.

Entry : a horse's price has moved `momentum_ticks` over `lookback_s` and the weight of money agrees.
        Shortening -> BACK at the best back price; drifting -> LAY at the best lay price (fill-or-kill).
Target: a passive closing order `target_ticks` better, sized to "green up" (same profit whoever wins).
Exit  : close at the market if the price goes `stop_ticks` against us, after `max_hold_s`,
        `exit_before_off_s` before the off, or when told to flatten.
"""
from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field

from . import ticks
from .broker import Order
from .config import AppCfg
from .market import Market, Runner

log = logging.getLogger("bfbot.trader")


def position(orders: list[Order]) -> tuple[float, float]:
    """(profit if the horse wins, profit if it loses) from the matched part of the orders."""
    w = lo = 0.0
    for o in orders:
        if o.matched <= 0:
            continue
        if o.side == "BACK":
            w += o.matched * (o.avg - 1)
            lo -= o.matched
        else:
            w -= o.matched * (o.avg - 1)
            lo += o.matched
    return w, lo


def green_order(w: float, lo: float, back_px: float | None, lay_px: float | None) -> tuple[str, float, float] | None:
    """(side, price, stake) that makes win and lose profit equal, or None if already flat (to the penny)."""
    if abs(w - lo) < 0.02:
        return None
    side, px = ("LAY", lay_px) if w > lo else ("BACK", back_px)
    if not px:
        return None
    stake = abs(w - lo) / px
    if stake < 0.01:
        return None
    return side, px, stake


def green_value(w: float, lo: float, back_px: float | None, lay_px: float | None) -> float:
    """What the position is worth if closed at these prices now (before commission)."""
    g = green_order(w, lo, back_px, lay_px)
    if g is None:
        return (w + lo) / 2 if abs(w - lo) < 0.02 else min(w, lo)
    side, px, st = g
    return lo + st if side == "LAY" else lo - st


@dataclass
class Trade:
    id: int
    market_id: str
    market: str
    sel: int
    runner: str
    side: str                       # entry side
    stake: float
    opened: float
    entry: float = 0.0
    target: float = 0.0
    state: str = "entering"         # entering | open | exiting | closed
    reason: str = ""
    closed: float = 0.0
    orders: list[Order] = field(default_factory=list)
    leftover: float = 0.0           # live: green-up too small for Betfair's minimum

    def pnl(self) -> tuple[float, float]:
        return position(self.orders)

    def live_orders(self) -> list[Order]:
        return [o for o in self.orders if o.live]

    def of(self, role: str) -> list[Order]:
        return [o for o in self.orders if o.role == role]


class Trader:
    def __init__(self, cfg: AppCfg, broker):
        self.cfg = cfg
        self.broker = broker
        self.open: dict[int, Trade] = {}
        self.closed: deque[Trade] = deque(maxlen=200)
        self.per_market: dict[str, int] = {}
        self.cool: dict[tuple[str, int], float] = {}
        self.flatten_all = False
        self.signals: dict[str, dict[int, str]] = {}    # market -> runner -> last signal text (for the dashboard)
        self._ids = 0
        self.on_close = None                              # callback(trade)

    # ------------------------------------------------------------------ main step
    async def step(self, m: Market, now: float, allow_entries: bool) -> None:
        for t in [t for t in self.open.values() if t.market_id == m.id]:
            try:
                await self._manage(t, m, now)
            except Exception as e:  # noqa: BLE001
                log.exception("managing trade %s failed: %s", t.id, e)
        if allow_entries and not self.flatten_all:
            await self._entries(m, now)

    # ------------------------------------------------------------------ entries
    def _signal(self, r: Runner, m: Market, now: float) -> str | None:
        s = self.cfg.strategy
        bb, bl = r.best_back, r.best_lay
        if bb is None or bl is None or r.spread is None:
            return None
        if not (s.min_price <= bb <= s.max_price) or r.spread > s.max_spread_ticks:
            return None
        mom = r.momentum(s.lookback_s, now)
        if mom is None:
            return None
        wom = r.wom
        if mom <= -s.momentum_ticks and wom >= s.wom_min and r.back[0][1] >= s.min_level_size:
            return "BACK"
        if mom >= s.momentum_ticks and wom <= -s.wom_min and r.lay[0][1] >= s.min_level_size:
            return "LAY"
        return None

    async def _entries(self, m: Market, now: float) -> None:
        s, rk = self.cfg.strategy, self.cfg.risk
        secs = m.secs_to_off(now)
        if not m.tradeable or not (s.entry_stop_s < secs <= s.window_start_s):
            return
        if self.per_market.get(m.id, 0) >= s.max_trades_per_market or len(self.open) >= rk.max_open_trades:
            return
        mt = self.cfg.markets.min_matched
        if m.total_matched is not None and m.total_matched < mt:
            return
        busy = {t.sel for t in self.open.values() if t.market_id == m.id}
        sig_view = self.signals.setdefault(m.id, {})
        for r in sorted(m.active_runners(), key=lambda x: x.best_back or 999):
            sig = self._signal(r, m, now)
            sig_view[r.sel] = sig or ""
            if not sig or r.sel in busy or self.cool.get((m.id, r.sel), 0) > now:
                continue
            px = r.best_back if sig == "BACK" else r.best_lay
            if sig == "LAY" and rk.stake * (px - 1) > rk.max_liability:
                continue
            await self._open(m, r, sig, px, now)
            return                                   # at most one new trade per market per tick

    async def _open(self, m: Market, r: Runner, side: str, px: float, now: float) -> None:
        s, rk = self.cfg.strategy, self.cfg.risk
        self._ids += 1
        t = Trade(self._ids, m.id, m.name, r.sel, r.name, side, rk.stake, now)
        o = Order(m.id, r.sel, side, px, rk.stake, role="entry", fok=True)
        t.orders.append(o)
        self.cool[(m.id, r.sel)] = now + s.cooldown_s
        await self.broker.place(o, m)
        if o.matched <= 0:
            log.info("entry missed: %s %s @ %s on %s (%s)", side, r.name, px, m.name, o.err or "price gone")
            return
        self.per_market[m.id] = self.per_market.get(m.id, 0) + 1
        t.entry = round(o.avg, 2)
        t.state = "open"
        self.open[t.id] = t
        t.target = ticks.add(t.entry, -s.target_ticks if side == "BACK" else s.target_ticks)
        w, lo = t.pnl()
        stake = abs(w - lo) / t.target
        tgt = Order(m.id, r.sel, "LAY" if side == "BACK" else "BACK", t.target, stake, role="target")
        t.orders.append(tgt)
        await self.broker.place(tgt, m)
        log.info("OPEN #%d %s £%.2f %s @ %.2f on %s, target %.2f", t.id, side, o.matched, r.name, t.entry, m.name, t.target)

    # ------------------------------------------------------------------ managing
    def _exit_reason(self, t: Trade, m: Market, r: Runner, now: float) -> str:
        s = self.cfg.strategy
        if self.flatten_all:
            return "flatten"
        if m.secs_to_off(now) <= s.exit_before_off_s:
            return "off soon"
        if now - t.opened >= s.max_hold_s:
            return "time"
        # stop once BOTH sides of the book have moved against us (a spread that just widens is not a stop)
        if t.side == "BACK" and r.best_lay and r.best_back and ticks.between(t.entry, r.best_lay) >= s.stop_ticks \
                and ticks.between(t.entry, r.best_back) >= s.stop_ticks - 1:
            return "stop"
        if t.side == "LAY" and r.best_back and r.best_lay and ticks.between(r.best_back, t.entry) >= s.stop_ticks \
                and ticks.between(r.best_lay, t.entry) >= s.stop_ticks - 1:
            return "stop"
        return ""

    async def _manage(self, t: Trade, m: Market, now: float) -> None:
        r = m.runners.get(t.sel)
        if r is None:
            return
        if not m.tradeable:
            if m.inplay or m.status == "CLOSED" or r.status != "ACTIVE":
                for o in t.live_orders():
                    await self.broker.cancel(o, m)
                self._close(t, "stuck: market went in-play" if m.inplay else f"market {m.status.lower()}", now)
            return
        if t.state == "open":
            tgt = t.of("target")
            if tgt and tgt[-1].status == "done":
                self._close(t, "target", now)
                return
            why = self._exit_reason(t, m, r, now)
            if not why:
                return
            for o in t.live_orders():
                await self.broker.cancel(o, m)
            t.state, t.reason = "exiting", why
        if t.state == "exiting":
            await self._work_exit(t, m, r, now)

    async def _work_exit(self, t: Trade, m: Market, r: Runner, now: float) -> None:
        rk = self.cfg.risk
        live = t.live_orders()
        if live:
            if now - live[-1].placed < 3:
                return
            for o in live:                     # not filled in 3 s: chase the price
                await self.broker.cancel(o, m)
        w, lo = t.pnl()
        g = green_order(w, lo, r.best_back, r.best_lay)
        if g is None:
            if r.best_back is None or r.best_lay is None:
                if abs(w - lo) >= 0.02:
                    return                         # no price to close at yet; try again next tick
            self._close(t, t.reason, now)
            return
        side, best, stake = g
        # willing to chase a few ticks; Betfair (and the paper broker) still match at the best price available
        px = ticks.add(best, rk.exit_slippage_ticks if side == "LAY" else -rk.exit_slippage_ticks)
        if self.broker.kind == "live" and stake < rk.min_stake:
            t.leftover = stake
            log.warning("#%d: green-up of £%.2f is below Betfair's £%.2f minimum; small position left on %s",
                        t.id, stake, rk.min_stake, t.runner)
            self._close(t, t.reason + " (small leftover)", now)
            return
        o = Order(m.id, t.sel, side, px, stake, role="exit")
        t.orders.append(o)
        await self.broker.place(o, m)
        w, lo = t.pnl()
        if green_order(w, lo, r.best_back or px, r.best_lay or px) is None:
            self._close(t, t.reason, now)

    def _close(self, t: Trade, reason: str, now: float) -> None:
        t.state, t.reason, t.closed = "closed", reason, now
        self.open.pop(t.id, None)
        self.closed.appendleft(t)
        w, lo = t.pnl()
        log.info("CLOSE #%d %s %s: %+.2f if it wins / %+.2f if it loses (%s, %.0fs)", t.id, t.side, t.runner, w, lo,
                 reason, now - t.opened)
        if self.on_close:
            self.on_close(t)

    def open_value(self, markets: dict[str, Market]) -> float:
        tot = 0.0
        for t in self.open.values():
            m = markets.get(t.market_id)
            r = m.runners.get(t.sel) if m else None
            w, lo = t.pnl()
            tot += green_value(w, lo, r.best_back if r else None, r.best_lay if r else None) if r else min(w, lo)
        return tot
