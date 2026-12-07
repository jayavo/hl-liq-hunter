"""Micro-scalper: many small trades a day, each aiming for fees + about £1 net.

PAPER ONLY. It runs inside the same engine process as the liquidation bot, shares its websocket
feed, and keeps its own balance and ledger rows (mode "scalp"), so it never touches the
liquidation bot's money or numbers.

Pattern (order-flow continuation, the most common short-horizon edge people use on perps):
  1. Book imbalance: top-N bid $ vs ask $. Buyers stacked on the bid = pressure up.
  2. Trade flow: aggressive buy $ vs sell $ over the last few seconds (who is hitting market).
  3. Micro trend: mid above/below its ~30s EMA, so we only scalp with the short-term move.
  All three agree -> post a MAKER limit at the touch (best bid for a long, best ask for a short).
  Maker fills pay 0.015% instead of 0.045%, which is what makes tiny targets possible at all.

Exits:
  * take profit: a maker limit placed so that net PnL after both fees is target_net_usd.
  * stop loss: taker exit if price moves against us by about the same distance as the target
    (stop_net_usd), so a loss is not much bigger than a win.
  * breakeven: once price has gone breakeven_frac of the way to the target, the stop moves to
    entry + fees, so a winner that turns round costs about nothing.
  * time stop: taker exit after max_hold_sec.

Paper fills are conservative: a resting maker order only fills when a real trade prints
THROUGH its price (not merely touches it), because in reality we'd be at the back of the queue.
"""
from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field

from . import liqmath as lm
from .ledger import day_start

log = logging.getLogger("liqhunter.scalp")
MODE = "scalp"


@dataclass
class ScalpOrder:
    coin: str
    is_long: bool        # True = buy order
    px: float
    size: float
    placed: float
    kind: str            # "entry" or "tp"


@dataclass
class ScalpPos:
    coin: str
    is_long: bool
    size: float
    entry: float
    opened: float
    fees: float
    tp_px: float
    sl_px: float
    be: bool = False     # stop already moved to breakeven

    def upnl(self, px: float) -> float:
        return ((px - self.entry) if self.is_long else (self.entry - px)) * self.size


@dataclass
class CoinFlow:
    trades: deque = field(default_factory=lambda: deque(maxlen=4000))  # (ts, is_buy, usd)
    ema: float = 0.0
    ema_ts: float = 0.0
    imb: float = 0.0
    flow: float = 0.0
    flow_usd: float = 0.0
    signal: str = ""


class Scalper:
    def __init__(self, cfg, markets, ledger):
        self.cfg = cfg                  # ScalpCfg
        self.markets = markets
        self.ledger = ledger
        self.flow = {c: CoinFlow() for c in cfg.coins}
        self.orders: dict[str, ScalpOrder] = {}     # coin -> resting maker order
        self.pos: dict[str, ScalpPos] = {}
        self.cooldown: dict[str, float] = {}
        self.halted = ""
        self.fills: deque = deque(maxlen=30)
        self.placed = 0
        self.cancelled = 0
        self._day = day_start()
        self._eq_start = self.equity_realized()

    # ---------------------------------------------------------------- money
    def equity_realized(self) -> float:
        return self.cfg.paper_balance_usd + self.ledger.stats(MODE)["pnl_all"]

    def equity(self) -> float:
        return self.equity_realized() + sum(p.upnl(self.markets[p.coin].px) for p in self.pos.values())

    # ---------------------------------------------------------------- feed
    def on_trade(self, coin: str, is_buy: bool, px: float, sz: float, ts: float | None = None) -> None:
        f = self.flow.get(coin)
        if f is None or px <= 0:
            return
        now = ts or time.time()
        f.trades.append((now, is_buy, px * sz))
        # resting maker orders fill only when a trade prints through them
        o = self.orders.get(coin)
        if o:
            through = (px < o.px) if o.is_long else (px > o.px)   # is_long = buy order
            if through:
                self._fill(o, now)

    def _fill(self, o: ScalpOrder, now: float) -> None:
        c = self.cfg
        del self.orders[o.coin]
        fee = o.px * o.size * c.maker_fee_pct / 100
        if o.kind == "entry":
            tp_dist = (c.target_net_usd + 2 * fee) / o.size   # cover maker fee both ways + target
            tp = o.px + tp_dist if o.is_long else o.px - tp_dist
            sl_dist = c.stop_net_usd / o.size                    # stop distance about equal to the target
            sl = o.px - sl_dist if o.is_long else o.px + sl_dist
            p = ScalpPos(o.coin, o.is_long, o.size, o.px, now, fee, tp, sl)
            self.pos[o.coin] = p
            self.orders[o.coin] = ScalpOrder(o.coin, not o.is_long, tp, o.size, now, "tp")
            log.info("scalp %s %s filled %s, tp %s sl %s", o.coin, "long" if o.is_long else "short",
                     _f(o.px), _f(tp), _f(sl))
        else:
            p = self.pos.get(o.coin)
            if p:
                self._close(p, o.px, fee, "tp", now)

    def _close(self, p: ScalpPos, px: float, exit_fee: float, why: str, now: float) -> None:
        self.pos.pop(p.coin, None)
        self.orders.pop(p.coin, None)
        fees = p.fees + exit_fee
        pnl = p.upnl(px) - fees
        self.ledger.record(MODE, p.coin, "long" if p.is_long else "short", p.size, p.entry, px, p.opened, now,
                           pnl, fees, why)
        self.fills.appendleft((now, p.coin, "long" if p.is_long else "short", pnl, why))
        self.cooldown[p.coin] = now + self.cfg.cooldown_sec
        log.info("scalp %s closed %s pnl %+.2f (fees %.2f)", p.coin, why, pnl, fees)

    # ---------------------------------------------------------------- loop
    def tick(self, now: float | None = None) -> None:
        c = self.cfg
        now = now or time.time()
        if day_start(now) != self._day:
            self._day = day_start(now)
            self._eq_start = self.equity_realized()
            if self.halted.startswith("daily"):
                self.halted = ""
        eq = self.equity()
        if not self.halted and eq - self._eq_start <= -c.max_daily_loss_usd:
            self.halted = "daily loss limit"
            log.warning("scalper halted: daily loss limit hit, flattening")
            self.flatten(now)
        if not self.halted and eq < c.min_equity_usd:
            self.halted = f"equity below ${c.min_equity_usd:.0f}"
            log.warning("scalper halted: %s", self.halted)
            self.flatten(now)
        for coin in c.coins:
            m = self.markets.get(coin)
            if not m or not m.bids or not m.asks:
                continue
            self._signals(coin, m, now)
            p = self.pos.get(coin)
            if p:
                mid = m.mid or m.px
                tp_dist = abs(p.tp_px - p.entry)
                gain = (mid - p.entry) if p.is_long else (p.entry - mid)
                if not p.be and gain >= c.breakeven_frac * tp_dist:
                    # lock in: stop moves to entry + both fees, so a reversal costs ~nothing
                    cover = p.entry * (c.maker_fee_pct + c.taker_fee_pct) / 100
                    p.sl_px = p.entry + cover if p.is_long else p.entry - cover
                    p.be = True
                hit_sl = mid <= p.sl_px if p.is_long else mid >= p.sl_px
                if hit_sl or now - p.opened >= c.max_hold_sec:
                    px = m.bids[0][0] if p.is_long else m.asks[0][0]          # taker exit at the touch
                    self._close(p, px, px * p.size * c.taker_fee_pct / 100, "stop" if hit_sl else "time", now)
                continue
            o = self.orders.get(coin)
            if o and o.kind == "entry":
                f = self.flow[coin]
                want = "long" if o.is_long else "short"
                if now - o.placed >= c.entry_timeout_sec or f.signal != want:
                    del self.orders[coin]
                    self.cancelled += 1
                continue
            if self.halted or now < self.cooldown.get(coin, 0) or len(self.pos) >= c.max_open:
                continue
            sig = self.flow[coin].signal
            if sig:
                is_long = sig == "long"
                px = m.bids[0][0] if is_long else m.asks[0][0]
                size = lm.round_size(c.notional_usd / px, m.sz_decimals)
                if size * px < 10:
                    continue
                self.orders[coin] = ScalpOrder(coin, is_long, px, size, now, "entry")
                self.placed += 1

    def _signals(self, coin: str, m, now: float) -> None:
        c = self.cfg
        f = self.flow[coin]
        n = c.book_levels
        bid_usd = sum(px * sz for px, sz in m.bids[:n])
        ask_usd = sum(px * sz for px, sz in m.asks[:n])
        f.imb = (bid_usd - ask_usd) / (bid_usd + ask_usd) if bid_usd + ask_usd else 0.0
        while f.trades and f.trades[0][0] < now - c.flow_window_sec:
            f.trades.popleft()
        buy = sum(u for _, b, u in f.trades if b)
        sell = sum(u for _, b, u in f.trades if not b)
        f.flow_usd = buy + sell
        f.flow = (buy - sell) / f.flow_usd if f.flow_usd else 0.0
        mid = m.mid or m.px
        spread_ok = (m.asks[0][0] - m.bids[0][0]) / mid * 100 <= c.max_spread_pct if mid else False
        if f.ema <= 0:
            f.ema, f.ema_ts = mid, now
        else:
            a = min(1.0, (now - f.ema_ts) / c.ema_sec)
            f.ema += (mid - f.ema) * a
            f.ema_ts = now
        enough = f.flow_usd >= c.min_flow_usd and spread_ok
        if enough and f.imb >= c.min_imbalance and f.flow >= c.min_flow_ratio and mid > f.ema:
            f.signal = "long"
        elif enough and f.imb <= -c.min_imbalance and f.flow <= -c.min_flow_ratio and mid < f.ema:
            f.signal = "short"
        else:
            f.signal = ""

    def flatten(self, now: float | None = None) -> None:
        now = now or time.time()
        self.orders.clear()
        for p in list(self.pos.values()):
            m = self.markets[p.coin]
            px = (m.bids[0][0] if p.is_long else m.asks[0][0]) if m.bids and m.asks else m.px
            self._close(p, px, px * p.size * self.cfg.taker_fee_pct / 100, "flatten", now)

    # ---------------------------------------------------------------- view
    def snapshot(self) -> dict:
        st = self.ledger.stats(MODE)
        now = time.time()
        return {
            "enabled": True, "halted": self.halted, "equity": self.equity(),
            "pnl_today": self.equity_realized() - self._eq_start, "trades_today": st["trades_today"],
            "trades": st["trades"], "wins": st["wins"], "losses": st["losses"], "pnl_all": st["pnl_all"],
            "fees_today": self._fees_today(), "placed": self.placed, "cancelled": self.cancelled,
            "target": self.cfg.target_net_usd, "notional": self.cfg.notional_usd,
            "coins": [{"coin": k, "imb": f.imb, "flow": f.flow, "sig": f.signal,
                       "pos": (lambda p: {"side": "long" if p.is_long else "short", "entry": p.entry,
                                          "upnl": p.upnl(self.markets[k].px), "age": now - p.opened})(self.pos[k])
                       if k in self.pos else None,
                       "order": self.orders[k].kind if k in self.orders else ""}
                      for k, f in self.flow.items()],
            "fills": list(self.fills)[:10],
        }

    def _fees_today(self) -> float:
        return self.ledger.db.execute("SELECT COALESCE(SUM(fees),0) FROM trades WHERE mode=? AND closed>=?",
                                      (MODE, day_start())).fetchone()[0]


def _f(x: float) -> str:
    return f"{x:,.5g}"
