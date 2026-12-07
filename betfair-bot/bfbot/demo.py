"""Made-up races for `bfbot run --demo`: lets you see the dashboard and the bot's behaviour with no account.
Prices are a random walk; demo profit or loss says NOTHING about real results."""
from __future__ import annotations

import math
import random
import time

from . import ticks
from .bfapi import iso

VENUES = ["Kempton", "Wolverhampton", "Newcastle", "Lingfield", "Southwell", "Dundalk", "Chelmsford", "Ascot"]
NAMES = ["Silver Comet", "Dancing Rebel", "Harbour Lights", "Mister Blue", "Quiet Storm", "Golden Ember", "Red Kite",
         "Northern Star", "Lucky Penny", "Brave Heart", "Sea Breeze", "Iron Duke", "Morning Glory", "Wild Card",
         "Velvet Night", "Copper Kettle", "Late Show", "Paper Tiger", "Stone Bridge", "Blue Monday"]


class _Horse:
    def __init__(self, sel: int, name: str, logit: float, rng: random.Random):
        self.sel, self.name, self.logit, self.rng = sel, name, logit, rng
        self.drift = 0.0


class _Race:
    def __init__(self, mid: str, start: float, venue: str, rng: random.Random):
        self.id, self.start, self.venue, self.rng = mid, start, venue, rng
        n = rng.randint(6, 10)
        names = rng.sample(NAMES, n)
        self.horses = [_Horse(1000 + i, names[i], rng.gauss(0, 0.9), rng) for i in range(n)]
        self.matched = rng.uniform(20000, 60000)
        self.winner: int | None = None
        self.last = time.time()

    def probs(self) -> list[float]:
        ex = [math.exp(h.logit) for h in self.horses]
        s = sum(ex)
        return [e / s for e in ex]

    def step(self, now: float) -> None:
        dt = min(5.0, now - self.last)
        self.last = now
        if dt <= 0 or now > self.start:
            return
        for h in self.horses:
            h.drift = 0.95 * h.drift + self.rng.gauss(0, 0.0012) * math.sqrt(dt)   # moves come in runs
            h.logit += h.drift * dt + self.rng.gauss(0, 0.004) * math.sqrt(dt)
        self.matched += self.rng.uniform(50, 400) * dt * (1 + 3 * max(0, 1 - (self.start - now) / 600))

    def book(self, now: float) -> dict:
        status, inplay = "OPEN", False
        if now >= self.start + 75:
            status = "CLOSED"
            if self.winner is None:
                p = self.probs()
                self.winner = self.rng.choices([h.sel for h in self.horses], weights=p)[0]
        elif now >= self.start + 10:
            inplay = True
        elif now >= self.start:
            status = "SUSPENDED"
        runners = []
        for h, p in zip(self.horses, self.probs()):
            fair = min(900.0, max(1.02, 1 / max(p, 1e-3)))
            back = ticks.PRICES[ticks.idx(fair)]
            if back > fair:
                back = ticks.add(back, -1)
            gap = 1 if self.rng.random() < 0.85 else 2
            lay = ticks.add(back, gap)
            tilt = max(-0.8, min(0.8, h.drift * 150 + self.rng.gauss(0, 0.35)))   # money leans the way it is moving
            base = 30 + 3000 * p
            bsz = [round(base * self.rng.uniform(0.3, 1.6) * (1 - tilt * 0.6), 2) for _ in range(3)]
            lsz = [round(base * self.rng.uniform(0.3, 1.6) * (1 + tilt * 0.6), 2) for _ in range(3)]
            rs = {"selectionId": h.sel, "status": "ACTIVE", "lastPriceTraded": self.rng.choice([back, lay]),
                  "ex": {"availableToBack": [{"price": ticks.add(back, -i), "size": bsz[i]} for i in range(3)],
                         "availableToLay": [{"price": ticks.add(lay, i), "size": lsz[i]} for i in range(3)]}}
            if status == "CLOSED":
                rs["status"] = "WINNER" if h.sel == self.winner else "LOSER"
                rs["ex"] = {"availableToBack": [], "availableToLay": []}
            runners.append(rs)
        return {"marketId": self.id, "status": status, "inplay": inplay, "betDelay": 1 if inplay else 0,
                "isMarketDataDelayed": False, "totalMatched": round(self.matched, 2), "runners": runners}


class DemoExchange:
    """Stands in for BfApi in demo mode."""
    login_kind = "demo"

    def __init__(self, seed: int = 11, gap_s: int = 300):
        self.rng = random.Random(seed)
        self.gap = gap_s
        self.races: dict[str, _Race] = {}
        self.n = 0
        self.calls = 0
        now = time.time()
        self.next_start = now + 330            # first race inside the trading window soon after launch
        self._top_up(now)

    def _top_up(self, now: float) -> None:
        while len([r for r in self.races.values() if r.start > now]) < 6:
            self.n += 1
            mid = f"1.9{self.n:08d}"
            self.races[mid] = _Race(mid, self.next_start, self.rng.choice(VENUES), self.rng)
            self.next_start += self.gap
        for k in [k for k, r in self.races.items() if now > r.start + 3600]:
            del self.races[k]

    async def login(self):
        return None

    async def keep_alive(self):
        return None

    async def get_account_funds(self) -> dict:
        return {"availableToBetBalance": 0.0, "exposure": 0.0}

    async def list_market_catalogue(self, *a, **k) -> list[dict]:
        now = time.time()
        self._top_up(now)
        out = []
        for r in sorted(self.races.values(), key=lambda x: x.start):
            if r.start < now - 300:
                continue
            out.append({"marketId": r.id, "marketStartTime": iso(r.start),
                        "event": {"venue": r.venue, "name": r.venue},
                        "runners": [{"selectionId": h.sel, "runnerName": h.name} for h in r.horses]})
        return out

    async def list_market_book(self, ids: list[str], depth: int = 3) -> list[dict]:
        now = time.time()
        self.calls += 1
        out = []
        for i in ids:
            r = self.races.get(i)
            if r:
                r.step(now)
                out.append(r.book(now))
        return out
