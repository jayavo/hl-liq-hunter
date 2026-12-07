"""Order handling. PaperBroker pretends against the real order book; LiveBroker sends real orders.

All orders are LIMIT orders that LAPSE at the off, so nothing unmatched is ever carried in-play."""
from __future__ import annotations

import itertools
import logging
import time
from dataclasses import dataclass

from .market import Market

log = logging.getLogger("bfbot.broker")
_ids = itertools.count(1)


@dataclass
class Order:
    market_id: str
    sel: int
    side: str                 # BACK | LAY
    price: float
    size: float
    role: str = ""            # entry | target | exit
    fok: bool = False         # fill-or-kill: all at once or nothing
    matched: float = 0.0
    avg: float = 0.0
    status: str = "new"       # new | open | done | cancelled | failed
    bet_id: str = ""
    err: str = ""
    placed: float = 0.0
    id: int = 0

    def __post_init__(self):
        self.id = self.id or next(_ids)
        self.size = round(self.size, 2)

    @property
    def remaining(self) -> float:
        return max(0.0, round(self.size - self.matched, 2))

    @property
    def live(self) -> bool:
        return self.status in ("new", "open")

    def add_fill(self, size: float, price: float) -> None:
        if size <= 0:
            return
        tot = self.matched + size
        self.avg = (self.avg * self.matched + price * size) / tot
        self.matched = round(tot, 2)
        if self.remaining <= 0.005:
            self.status = "done"


class PaperBroker:
    kind = "paper"

    def __init__(self, fill: str = "through"):
        self.fill = fill
        self.open: dict[int, Order] = {}

    async def place(self, o: Order, m: Market) -> None:
        o.placed = time.time()
        r = m.runners.get(o.sel)
        if not m.tradeable or r is None:
            o.status, o.err = "failed", "market not open"
            return
        if o.side == "BACK":
            levels = [(p, s) for p, s in r.back if p >= o.price - 1e-9]
        else:
            levels = [(p, s) for p, s in r.lay if p <= o.price + 1e-9]
        avail = sum(s for _, s in levels)
        if o.fok and avail + 1e-9 < o.size:
            o.status = "done"          # killed: nothing matched
            return
        o.status = "open"
        need = o.size
        for p, s in levels:
            take = min(need, s)
            o.add_fill(take, p)
            need -= take
            if need <= 0.005:
                break
        if o.status == "open":
            if o.fok:
                o.status = "done"
            else:
                self.open[o.id] = o

    async def cancel(self, o: Order, m: Market | None = None) -> None:
        if o.live:
            o.status = "cancelled"
        self.open.pop(o.id, None)

    async def sync(self, markets: dict[str, Market]) -> None:
        for o in list(self.open.values()):
            m = markets.get(o.market_id)
            if m is None:
                continue
            if not m.tradeable:
                o.status = "cancelled"         # LAPSE at the off / suspension
                self.open.pop(o.id, None)
                continue
            r = m.runners.get(o.sel)
            if r is None:
                continue
            if self._filled(o, r):
                o.add_fill(o.remaining, o.price)
                o.status = "done"
                self.open.pop(o.id, None)

    def _filled(self, o: Order, r) -> bool:
        p = o.price
        if o.side == "BACK":
            # someone now offers >= our price (crossing), or all backers' money at our price is gone
            if r.best_back is not None and r.best_back >= p - 1e-9:
                return True
            if r.best_lay is not None and r.best_lay > p + 1e-9:
                return True
            return self.fill == "touch" and r.ltp is not None and r.ltp >= p - 1e-9
        if r.best_lay is not None and r.best_lay <= p + 1e-9:
            return True
        if r.best_back is not None and r.best_back < p - 1e-9:
            return True
        return self.fill == "touch" and r.ltp is not None and r.ltp <= p + 1e-9


class LiveBroker:
    kind = "live"

    def __init__(self, api):
        self.api = api
        self.open: dict[str, Order] = {}     # bet id -> order

    async def place(self, o: Order, m: Market) -> None:
        o.placed = time.time()
        lim = {"size": round(o.size, 2), "price": o.price}
        if o.fok:
            lim["timeInForce"] = "FILL_OR_KILL"
        else:
            lim["persistenceType"] = "LAPSE"
        ins = {"selectionId": o.sel, "handicap": 0, "side": o.side, "orderType": "LIMIT", "limitOrder": lim}
        try:
            res = await self.api.place_orders(o.market_id, [ins], ref=f"bfbot-{o.id}-{int(o.placed)}")
        except Exception as e:  # noqa: BLE001
            o.status, o.err = "failed", str(e)
            log.warning("placeOrders failed: %s", e)
            return
        rep = (res.get("instructionReports") or [{}])[0]
        if res.get("status") != "SUCCESS" or rep.get("status") != "SUCCESS":
            o.status = "failed"
            o.err = rep.get("errorCode") or res.get("errorCode") or "FAILURE"
            log.warning("order refused: %s %s %.2f@%s %s", o.side, o.sel, o.size, o.price, o.err)
            return
        o.bet_id = str(rep.get("betId", ""))
        o.matched = round(float(rep.get("sizeMatched", 0) or 0), 2)
        o.avg = float(rep.get("averagePriceMatched", 0) or 0)
        if o.fok or o.remaining <= 0.005:
            o.status = "done"
        else:
            o.status = "open"
            self.open[o.bet_id] = o

    async def _refresh(self, bet_ids: list[str]) -> None:
        cur = {str(c["betId"]): c for c in await self.api.list_current_orders(bet_ids)}
        for b in bet_ids:
            o = self.open.get(b)
            if o is None:
                continue
            c = cur.get(b)
            if c is None:                       # gone: lapsed/cancelled with nothing more matched
                if o.live:
                    o.status = "cancelled" if o.remaining > 0.005 else "done"
                self.open.pop(b, None)
                continue
            o.matched = round(float(c.get("sizeMatched", 0) or 0), 2)
            o.avg = float(c.get("averagePriceMatched", 0) or 0) or o.avg
            if c.get("status") == "EXECUTION_COMPLETE":
                o.status = "done" if o.remaining <= 0.005 else "cancelled"
                self.open.pop(b, None)

    async def cancel(self, o: Order, m: Market | None = None) -> None:
        if not o.live or not o.bet_id:
            o.status = "cancelled" if o.live else o.status
            return
        try:
            await self.api.cancel_orders(o.market_id, [o.bet_id])
        except Exception as e:  # noqa: BLE001
            log.warning("cancel failed for %s: %s", o.bet_id, e)
        await self._refresh([o.bet_id])
        if o.live:                 # Betfair still shows it: keep tracking fills, treat as cancelled
            o.status = "cancelled"

    async def sync(self, markets: dict[str, Market]) -> None:
        if self.open:
            await self._refresh(list(self.open))
