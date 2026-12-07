"""Market state built from Betfair market books.

Betfair naming, used throughout:
  back = the prices you can BACK at right now (money offered by layers), best = highest
  lay  = the prices you can LAY at right now (money offered by backers), best = lowest
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

from . import ticks


@dataclass
class Runner:
    sel: int
    name: str
    status: str = "ACTIVE"
    back: list[tuple[float, float]] = field(default_factory=list)
    lay: list[tuple[float, float]] = field(default_factory=list)
    ltp: float | None = None
    hist: deque = field(default_factory=lambda: deque(maxlen=600))   # (ts, mid tick index)

    @property
    def best_back(self) -> float | None:
        return self.back[0][0] if self.back else None

    @property
    def best_lay(self) -> float | None:
        return self.lay[0][0] if self.lay else None

    @property
    def spread(self) -> int | None:
        if not self.back or not self.lay:
            return None
        return ticks.between(self.back[0][0], self.lay[0][0])

    @property
    def mid(self) -> float | None:
        if not self.back or not self.lay:
            return None
        return (ticks.idx(self.back[0][0]) + ticks.idx(self.lay[0][0])) / 2

    @property
    def wom(self) -> float:
        """Weight of money, -1..1. Positive = more money waiting to back than to lay (pressure to shorten)."""
        b = sum(s for _, s in self.back)   # layers' money
        lay = sum(s for _, s in self.lay)  # backers' money
        return 0.0 if b + lay <= 0 else (lay - b) / (lay + b)

    def momentum(self, lookback_s: float, now: float) -> float | None:
        """Ticks the mid price moved over the lookback; negative = shortening. None until enough history."""
        if len(self.hist) < 2 or self.mid is None:
            return None
        if now - self.hist[0][0] < lookback_s * 0.8:
            return None
        ref = self.hist[0][1]
        for ts, m in self.hist:
            if ts > now - lookback_s:
                break
            ref = m
        return self.mid - ref


@dataclass
class Market:
    id: str
    name: str
    venue: str
    start: float
    runners: dict[int, Runner]
    status: str = "OPEN"
    inplay: bool = False
    delayed: bool | None = None
    total_matched: float | None = None
    bet_delay: int = 0
    updated: float = 0.0
    winner: int | None = None

    def secs_to_off(self, now: float | None = None) -> float:
        return self.start - (now or time.time())

    @property
    def tradeable(self) -> bool:
        return self.status == "OPEN" and not self.inplay and self.bet_delay == 0

    def active_runners(self) -> list[Runner]:
        return [r for r in self.runners.values() if r.status == "ACTIVE"]


def from_catalogue(c: dict) -> Market:
    ev = c.get("event", {})
    from .bfapi import to_ts
    start = to_ts(c.get("marketStartTime"))
    venue = ev.get("venue") or ev.get("name", "")
    runners = {int(r["selectionId"]): Runner(int(r["selectionId"]), r.get("runnerName", str(r["selectionId"])))
               for r in c.get("runners", [])}
    name = f"{time.strftime('%H:%M', time.localtime(start))} {venue}"
    return Market(c["marketId"], name, venue, start, runners)


def apply_book(m: Market, b: dict, now: float | None = None) -> None:
    now = now or time.time()
    m.status = b.get("status", m.status)
    m.inplay = bool(b.get("inplay", False))
    m.delayed = b.get("isMarketDataDelayed", m.delayed)
    m.bet_delay = int(b.get("betDelay", 0) or 0)
    tm = b.get("totalMatched")
    m.total_matched = float(tm) if tm is not None and not m.delayed else m.total_matched
    m.updated = now
    for rb in b.get("runners", []):
        sel = int(rb["selectionId"])
        r = m.runners.get(sel)
        if r is None:
            r = m.runners[sel] = Runner(sel, str(sel))
        r.status = rb.get("status", r.status)
        if r.status == "WINNER":
            m.winner = sel
        ex = rb.get("ex", {})
        r.back = [(float(x["price"]), float(x["size"])) for x in ex.get("availableToBack", [])]
        r.lay = [(float(x["price"]), float(x["size"])) for x in ex.get("availableToLay", [])]
        r.ltp = rb.get("lastPriceTraded", r.ltp)
        if r.mid is not None:
            r.hist.append((now, r.mid))
