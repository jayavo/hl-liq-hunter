"""Discovers traders, tracks their positions' liquidation prices, and infers liquidations.

Hyperliquid has no public 'liquidations' feed, so we:
  1. discover addresses from the public trades stream (each trade lists buyer and seller)
     and optionally seed from the public leaderboard,
  2. poll clearinghouseState for each address (gives liquidationPx per position),
     refreshing positions near their liq price far more often,
  3. treat a position as liquidated when the mark price crosses its liquidationPx
     (Hyperliquid liquidates on mark price), then re-poll the address to confirm.
"""
from __future__ import annotations

import asyncio
import heapq
import logging
import time
from collections import deque
from dataclasses import dataclass

log = logging.getLogger("liqhunter.tracker")


@dataclass
class TrackedPos:
    addr: str
    coin: str
    side: str           # long / short
    size: float         # coins, positive
    entry: float
    liq_px: float
    usd: float          # notional at last refresh
    lev: float
    updated: float


@dataclass
class LiqEvent:
    ts: float
    coin: str
    side: str
    px: float           # liquidation price that was crossed
    usd: float
    addr: str


class Tracker:
    def __init__(self, coins: list[str], min_usd: float, max_addrs: int,
                 near_pct: float, near_sec: float, far_sec: float):
        self.coins = set(coins)
        self.min_usd = min_usd
        self.max_addrs = max_addrs
        self.near_pct = near_pct
        self.near_sec = near_sec
        self.far_sec = far_sec
        self.by_coin: dict[str, dict[str, TrackedPos]] = {c: {} for c in coins}
        self.addrs: dict[str, float] = {}           # addr -> last refresh ts
        self._queue: list[tuple[float, str]] = []    # (due_ts, addr)
        self._queued: set[str] = set()
        self.events: deque[LiqEvent] = deque(maxlen=5000)
        self.refreshes = 0
        self.liq_pending: set[str] = set()

    # ---------- discovery ----------
    def add_address(self, addr: str, due: float | None = None) -> None:
        addr = addr.lower()
        if addr in self.addrs or addr in self._queued:
            return
        if len(self.addrs) + len(self._queued) >= self.max_addrs:
            return
        self._push(addr, due if due is not None else time.time())

    def _push(self, addr: str, due: float) -> None:
        heapq.heappush(self._queue, (due, addr))
        self._queued.add(addr)

    def due_addresses(self, now: float, limit: int) -> list[str]:
        out = []
        while self._queue and self._queue[0][0] <= now and len(out) < limit:
            _, a = heapq.heappop(self._queue)
            self._queued.discard(a)
            out.append(a)
        return out

    # ---------- refresh ----------
    def apply_state(self, addr: str, state: dict, marks: dict[str, float], now: float | None = None) -> None:
        """Ingest a clearinghouseState response."""
        now = now or time.time()
        addr = addr.lower()
        self.refreshes += 1
        self.addrs[addr] = now
        self.liq_pending.discard(addr)
        seen = set()
        nearest = None
        for ap in state.get("assetPositions", []):
            p = ap.get("position", ap)
            coin = p.get("coin")
            if coin not in self.coins:
                continue
            szi = float(p.get("szi") or 0)
            liq = p.get("liquidationPx")
            if szi == 0 or liq in (None, "", "0"):
                continue
            liq = float(liq)
            mark = marks.get(coin) or float(p.get("entryPx") or 0)
            usd = abs(szi) * mark
            if usd < self.min_usd:
                continue
            lev = p.get("leverage", {})
            lev_v = float(lev.get("value", 0)) if isinstance(lev, dict) else float(lev or 0)
            self.by_coin[coin][addr] = TrackedPos(addr, coin, "long" if szi > 0 else "short", abs(szi),
                                                  float(p.get("entryPx") or 0), liq, usd, lev_v, now)
            seen.add(coin)
            if mark:
                d = abs(mark - liq) / mark * 100
                nearest = d if nearest is None else min(nearest, d)
        for coin, book in self.by_coin.items():
            if coin not in seen:
                book.pop(addr, None)
        # schedule next refresh: near liq => fast, has positions => slow, nothing => rare
        if nearest is not None and nearest <= self.near_pct:
            delay = self.near_sec
        elif seen:
            delay = self.far_sec
        else:
            delay = self.far_sec * 6
        self._push(addr, now + delay)

    def insert(self, pos: TrackedPos) -> None:
        """Direct insert (demo mode and tests)."""
        self.by_coin.setdefault(pos.coin, {})[pos.addr] = pos
        self.addrs[pos.addr] = pos.updated

    # ---------- liquidation inference ----------
    def on_mark(self, coin: str, mark: float, now: float | None = None) -> list[LiqEvent]:
        book = self.by_coin.get(coin)
        if not book or mark <= 0:
            return []
        now = now or time.time()
        out = []
        for addr, p in list(book.items()):
            crossed = (p.side == "long" and mark <= p.liq_px) or (p.side == "short" and mark >= p.liq_px)
            if crossed:
                ev = LiqEvent(now, coin, p.side, p.liq_px, p.size * p.liq_px, addr)
                out.append(ev)
                self.events.append(ev)
                del book[addr]
                # re-poll soon to pick up any remainder after a partial liquidation
                if addr not in self._queued:
                    self.liq_pending.add(addr)
                    self._push(addr, now + 5)
        return out

    def liqs(self, coin: str) -> list[tuple[float, float]]:
        return [(p.liq_px, p.usd) for p in self.by_coin.get(coin, {}).values()]

    def positions(self, coin: str) -> list[TrackedPos]:
        return list(self.by_coin.get(coin, {}).values())

    @property
    def n_positions(self) -> int:
        return sum(len(b) for b in self.by_coin.values())


async def refresh_loop(tracker: Tracker, info, marks_fn, stop: asyncio.Event, workers: int = 4) -> None:
    """Pull due addresses and refresh them, respecting the shared rate limiter in `info`."""
    sem = asyncio.Semaphore(workers)

    async def one(addr: str):
        async with sem:
            try:
                st = await info.clearinghouse(addr)
                tracker.apply_state(addr, st or {}, marks_fn())
            except Exception as e:  # noqa: BLE001
                log.debug("refresh %s failed: %s", addr, e)
                tracker._push(addr, time.time() + 60)

    while not stop.is_set():
        due = tracker.due_addresses(time.time(), workers * 4)
        if not due:
            await asyncio.sleep(0.5)
            continue
        await asyncio.gather(*(one(a) for a in due))
